"""Cadence/Calibre execution for the layout generator (Virtuoso replay, strmout, Calibre LVS/DRC).

Host paths come from the site profile key ``layout_profile`` (native/profiles/layout-*.json).
Every tool call runs under the profile's lock command (``configured layout lock``), in a
private working directory with its own cds.lib and TMPDIR. Nothing outside the given
output directories is written.
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Calibre rule files relative to the layout profile ``pdks.<id>.root``, unless the entry names its own
# (``lvs_deck``, ``drc_deck``, ``source_added``: relative to root or absolute). Report names and the deck language
# (TVF: ``#!tvf`` first line, generator additions in ``tvf::VERBATIM``; plain SVRF: appended as they are) are read
# from the deck itself, never from the PDK name.
LVS_DECK_DEFAULT = 'Calibre/lvs/calibre.lvs'
DRC_DECK_DEFAULT = 'Calibre/drc/calibre.drc'
SOURCE_ADDED_DEFAULT = 'Calibre/lvs/source.added'


def pdk_file(entry, key, default):
    """Path of a PDK rule file of a layout profile ``pdks.<id>`` entry: ``entry[key]`` (absolute or relative to the
    entry root), else ``root/default``; None without a root for a relative path."""
    rel = (entry or {}).get(key) or default
    p = Path(str(rel))
    if p.is_absolute():
        return p
    root = (entry or {}).get('root')
    return Path(root) / p if root else None


def deck_value(text, key):
    """The quoted value of the first ``<key> "<value>"`` statement of a Calibre deck (``DRC SUMMARY REPORT``,
    ``LVS REPORT``), else None."""
    m = re.search(r'(?m)^%s\s+"([^"]+)"' % re.escape(key), text)
    return m.group(1) if m else None


def svrf_additions(deck_text, extra_svrf):
    """Generator SVRF statements appended to a deck: inside ``tvf::VERBATIM`` for a TVF deck (``#!tvf``), as they
    are for a plain SVRF deck."""
    if deck_text.lstrip().startswith('#!tvf'):
        return '\n# generator additions\ntvf::VERBATIM {\n%s\n}\n' % extra_svrf
    return '\n// generator additions\n%s\n' % extra_svrf


def _stderr(msg):
    import sys
    print(msg, file=sys.stderr)



def load_profile(path=None):
    if path is None:
        from .. import site
        rel = site.load().get('layout_profile')
        if not rel:
            return {}
        path = site.resolve(rel) if hasattr(site, 'resolve') else rel
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    prof = json.loads(p.read_text())
    prof['_path'] = str(p)
    return prof


class Tools(object):
    def __init__(self, workdir, pdk='demo_a', profile=None, log=None):
        log = log or _stderr
        self.prof = load_profile(profile)
        if pdk not in self.prof.get('pdks', {}):
            raise ValueError('Configure a layout tool profile for %s before running EDA tools' % pdk)
        self.pdk = self.prof['pdks'][pdk]
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.tmp = self.workdir / 'tmp'
        self.tmp.mkdir(exist_ok=True)
        self.log = log

    # ---------------------------------------------------------- environment
    def env(self, home):
        e = dict(os.environ)
        e.update(self.prof['env'])
        e['PATH'] = os.pathsep.join(self.prof['prepend_path'] + [e.get('PATH', '')])
        for k in ('TMPDIR', 'TMP', 'TEMP', 'CDS_TMP_DIR'):
            e[k] = str(self.tmp)
        e['HOME'] = str(home)

        return e

    def cds_lib(self, folder, libs):
        lines = list(self.prof['cds_lib_base']) + list(self.pdk['cds_lib'])
        for name, path in (libs or {}).items():
            if Path(path).exists():
                lines.append('DEFINE %s %s' % (name, path))
        (Path(folder) / 'cds.lib').write_text('\n'.join(lines) + '\n')
        return Path(folder) / 'cds.lib'

    def check_disk(self):
        st = os.statvfs('/')
        free = st.f_bavail * st.f_frsize / 1e9
        if free < self.prof.get('min_free_gb', 1.5):
            raise RuntimeError('free space on / is %.2f GB (< %.1f GB): stop' % (free, self.prof.get('min_free_gb', 1.5)))
        return free

    def run(self, argv, cwd, timeout=3600, stdout=None):
        self.check_disk()
        cmd = list(self.prof['lock_command']) + list(argv)
        t0 = time.time()
        with open(stdout or os.devnull, 'w') as out:
            p = subprocess.run(cmd, cwd=str(cwd), env=self.env(cwd), stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, time.time() - t0

    # ---------------------------------------------------------- Virtuoso
    def skill(self, il_text, name, libs=None, timeout=3600):
        """virtuoso -nograph -replay; returns (ok, log path, GEN_ lines)."""
        d = self.workdir / ('virtuoso_' + name)
        if d.exists():
            shutil.rmtree(str(d))
        d.mkdir(parents=True)
        self.cds_lib(d, libs)
        il = d / (name + '.il')
        il.write_text(il_text)
        log = d / (name + '.log')
        rc, dt = self.run(['virtuoso', '-nograph', '-replay', str(il), '-log', str(log)], d, timeout, stdout=str(d / 'virtuoso.out'))
        text = log.read_text(errors='replace') if log.exists() else ''
        lines = [l[3:] for l in text.splitlines() if l.startswith('\\o GEN_') or l.startswith('\\e *Error*')]
        return ('GEN_OK' in [l.strip() for l in lines]), log, lines

    def strmout(self, lib, cell, gds, libs):
        d = self.workdir / 'strmout'
        d.mkdir(exist_ok=True)
        self.cds_lib(d, libs)
        layermap = Path(self.pdk['root']) / self.pdk['layermap']
        rc, dt = self.run(['strmout', '-library', lib, '-topCell', cell, '-view', 'layout', '-strmFile', str(gds),
                           '-layerMap', str(layermap), '-logFile', str(d / ('strmout_%s.log' % cell)),
                           '-case', 'preserve', '-convertDot', 'node'], d, 1800, stdout=str(d / 'strmout.out'))
        if rc != 0 or not Path(gds).exists():
            raise RuntimeError('strmout failed (rc=%s), see %s' % (rc, d))
        return Path(gds)

    # ---------------------------------------------------------- Calibre
    def lvs(self, gds, top, cdl, rundir, extra_svrf='', hcells=None, src_top=None):
        rundir = Path(rundir)
        if rundir.exists():
            shutil.rmtree(str(rundir))
        rundir.mkdir(parents=True)
        deck = pdk_file(self.pdk, 'lvs_deck', LVS_DECK_DEFAULT)
        text = deck.read_text(errors='replace')
        text = _set_line(text, 'LAYOUT PRIMARY', '"%s"' % top)
        text = _set_line(text, 'LAYOUT PATH', '"%s"' % Path(gds).resolve())
        text = _set_line(text, 'SOURCE PRIMARY', '"%s"' % (src_top or top))
        text = _set_line(text, 'SOURCE PATH', '"%s"' % (rundir / 'source.cdl'))
        if extra_svrf:
            text += svrf_additions(text, extra_svrf)
        (rundir / 'lvs.deck').write_text(text)
        (rundir / 'source.cdl').write_text('.INCLUDE "%s"\n.INCLUDE "%s"\n' % (
            pdk_file(self.pdk, 'source_added', SOURCE_ADDED_DEFAULT), Path(cdl).resolve()))
        argv = ['calibre', '-lvs', '-hier', '-spice', 'svdb/layout.sp', '-turbo', str(self.prof.get('calibre_turbo', 4))]
        if hcells:
            (rundir / 'hcells').write_text(''.join('%s %s\n' % (a, b) for a, b in hcells))
            argv += ['-hcell', 'hcells']
        argv.append('lvs.deck')
        rc, dt = self.run(argv, rundir, 3600, stdout=str(rundir / 'lvs.out'))
        res = parse_lvs(rundir / (deck_value(text, 'LVS REPORT') or 'lvs.rep'), rc)
        res.update({'rundir': str(rundir), 'elapsed_s': round(dt, 1)})
        return res

    def drc(self, gds, top, rundir, switches_off=(), deck=None):
        rundir = Path(rundir)
        if rundir.exists():
            shutil.rmtree(str(rundir))
        rundir.mkdir(parents=True)
        deck = pdk_file(dict(self.pdk, drc_deck=deck) if deck else self.pdk, 'drc_deck', DRC_DECK_DEFAULT)
        text = deck.read_text(errors='replace')
        text = _set_line(text, 'LAYOUT PATH', '"%s"' % Path(gds).resolve())
        text = _set_line(text, 'LAYOUT PRIMARY', '"%s"' % top)
        for sw in switches_off:
            text = re.sub(r'(?m)^#DEFINE %s\b' % re.escape(sw), '//#DEFINE %s' % sw, text)
        (rundir / 'drc.deck').write_text(text)
        rc, dt = self.run(['calibre', '-drc', '-hier', '-turbo', str(self.prof.get('calibre_turbo', 4)), 'drc.deck'],
                          rundir, 3600, stdout=str(rundir / 'drc.out'))
        res = parse_drc(rundir / (deck_value(text, 'DRC SUMMARY REPORT') or 'DRC.rep'))
        res.update({'rc': rc, 'rundir': str(rundir), 'elapsed_s': round(dt, 1)})
        return res


def _set_line(text, key, value):
    new, n = re.subn(r'(?m)^%s .*$' % re.escape(key), '%s %s' % (key, value.replace('\\', '/')), text, count=1)
    if n != 1:
        raise RuntimeError('deck has no "%s" line' % key)
    return new


def parse_lvs(rep, rc=0):
    rep = Path(rep)
    out = {'rc': rc, 'report': str(rep), 'verdict': 'MISSING'}
    if not rep.exists():
        return out
    t = rep.read_text(errors='replace')
    ov = re.search(r'OVERALL COMPARISON RESULTS(.*?)\*{5,}', t, re.S)
    out['correct'] = bool(ov and re.search(r'#\s+CORRECT\s+#', ov.group(1)))
    out['incorrect'] = 'INCORRECT' in t
    out['not_compared'] = 'NOT COMPARED' in t
    cells = re.findall(r'^\s*(CORRECT|INCORRECT|NOT COMPARED)\s+(\S+)\s+(\S+)\s*$', t, re.M)
    out['cells'] = [{'status': a, 'layout': b, 'source': c} for a, b, c in cells]
    warn = re.findall(r'^\s*(?:LVS )?Warning:? .*$', t, re.M)
    out['warnings'] = warn[:10]
    out['errors'] = re.findall(r'^.*Error:.*$', t, re.M)[:10]
    ok = rc == 0 and out['correct'] and not out['incorrect'] and not out['not_compared'] and not out['errors']
    out['verdict'] = 'PASS' if ok else 'FAIL'
    return out


def parse_drc(rep, ignore=()):
    rep = Path(rep)
    out = {'report': str(rep), 'rules': {}}
    if not rep.exists():
        out['verdict'] = 'MISSING'
        return out
    t = rep.read_text(errors='replace')
    for m in re.finditer(r'^RULECHECK (\S+) \.+ TOTAL Result Count = (\d+)', t, re.M):
        n = int(m.group(2))
        if n:
            out['rules'][m.group(1)] = n
    out['total'] = sum(out['rules'].values())
    return out
