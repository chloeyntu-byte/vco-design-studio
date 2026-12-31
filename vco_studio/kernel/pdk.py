"""Read-only, live OA/CDF discovery and explicit PDK bindings.

Machine paths belong in a selected runtime profile. No PDK files or invoking
workspace are written. Every worker owns a new isolated cds.lib and process group.
"""
from __future__ import annotations
import atexit
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]


def sq(value):
    return json.dumps(str(value), ensure_ascii=True)


def load_profile(profile=None, *, fallback=None):
    """Use this host's runtime configuration before persisted binding/receipt profiles."""
    from . import site
    path = profile or os.environ.get('VCO_STUDIO_NATIVE_PROFILE')
    if not path:
        configured = site.load().get('native_profile')
        if configured:
            path = site.resolve(configured)
            if not path.is_absolute():
                path = ROOT / path
    path = path or fallback
    if isinstance(path, dict):
        return copy.deepcopy(path)
    if not path:
        return auto_profile()
    return json.loads(site.resolve(path).read_text())


def _cadence_tool(name):
    """A Cadence executable on PATH, else under $CDSHOME / $CDS_INST_DIR / $CDSDIR (tools/dfII/bin, tools/bin)."""
    import shutil
    found = shutil.which(name)
    if found:
        return found
    for var in ('CDSHOME', 'CDS_INST_DIR', 'CDSDIR'):
        root = os.environ.get(var)
        for sub in ('tools/dfII/bin', 'tools/bin', 'bin'):
            if root and (Path(root) / sub / name).is_file():
                return str(Path(root) / sub / name)
    return None


def auto_profile():
    """The runtime profile of this machine when none is configured: the virtuoso (and ocean) the user's own shell
    finds, its environment inherited as it is. A configured profile ($VCO_STUDIO_NATIVE_PROFILE or site
    ``native_profile``) is only needed for another Virtuoso or an environment script."""
    virtuoso = _cadence_tool('virtuoso')
    if not virtuoso:
        raise ValueError('Virtuoso was not found: start the Studio from a shell where `virtuoso` runs (its Cadence '
                         'environment loaded), or set $VCO_STUDIO_NATIVE_PROFILE to a JSON with "virtuoso" (and '
                         'optionally "environment_script", "ocean").')
    profile = {'name': 'auto', 'virtuoso': virtuoso, 'source': 'PATH'}
    ocean = _cadence_tool('ocean')
    if ocean:
        profile['ocean'] = ocean
    return profile


def virtuoso_profile(profile=None, *, fallback=None):
    """A usable profile for this host, or None when the executable is unavailable."""
    import shutil
    try:
        prof = load_profile(profile, fallback=fallback)
    except (OSError, ValueError):
        return None
    search = os.pathsep.join([*(prof.get('prepend_path') or ()), os.environ.get('PATH', '')])
    return prof if shutil.which(prof.get('virtuoso') or '', path=search) else None


class NativeWorkerError(RuntimeError):
    def __init__(self, folder, returncode, tail):
        self.returncode = returncode
        self.sigsegv = (returncode in (-signal.SIGSEGV, 128 + signal.SIGSEGV)
                        or 'Process was terminated with SIGSEGV signal' in tail)
        super().__init__('Native worker failed (exit %s); %s\n%s' % (returncode, folder, tail))


class WorkerStalled(TimeoutError):
    """A batch Virtuoso that went silent, stopped by us. ``phase``: ``start`` (its job had not begun: nothing was done, the same
    job can run again) or ``job``."""
    def __init__(self, folder, phase, seconds):
        self.folder, self.phase, self.seconds = str(folder), phase, seconds
        super().__init__('Native worker stalled %s: no new output for %d s (load average %.0f on %d CPUs); its files are in %s'
                         % ('while Virtuoso was starting' if phase == 'start' else 'in its job', seconds, os.getloadavg()[0],
                            os.cpu_count() or 1, folder))


def site_lock(library=None):
    """The site ``sim_lock_command`` (an argv prefix such as ``["my-lock", "run", "eda", "--"]``), or None when the
    site has none. The Studio runs its own Virtuoso calls under it (Discover devices, Resolve terminals and CDF, the
    work-library check); the native build holds it through ``runner.site_locked``."""
    from .runner import site_lock as _site_lock
    return _site_lock(library)


_CHILDREN = set()                   # process groups of run_skill children still running (pid == pgid)
_CHILDREN_LOCK = threading.Lock()


def _kill_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


SHARED_SERVERS = ('cdsXvnc',)          # Cadence's virtual display: whoever starts it, every job of the account uses it


def _proc_stat(pid):
    """(ppid, pgid, start time, command name) of a live process from /proc, or None."""
    try:
        text = Path('/proc/%d/stat' % pid).read_text()
    except OSError:
        return None
    end = text.rindex(')')
    fields = text[end + 2:].split()
    if fields[0] == 'Z':
        return None
    return int(fields[1]), int(fields[2]), fields[19], text[text.index('(') + 1:end]


def _process_table():
    table = {}
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            stat = _proc_stat(int(entry.name))
            if stat:
                table[int(entry.name)] = stat
    return table


def _tree(root):
    """({pid: start time}, shared) of ``root``, its process group and every descendant (children that left the group
    included). A shared display server is left out; ``shared`` tells whether one is in the group."""
    table = _process_table()
    found, frontier = {}, [root] + [pid for pid, stat in table.items() if stat[1] == root]
    shared = any(stat[1] == root and stat[3] in SHARED_SERVERS for stat in table.values())
    while frontier:
        pid = frontier.pop()
        if pid in found or (pid in table and table[pid][3] in SHARED_SERVERS):
            continue
        found[pid] = table[pid][2] if pid in table else None
        frontier += [child for child, stat in table.items() if stat[0] == pid]
    return {pid: start for pid, start in found.items() if start is not None}, shared


def stop_tree(proc, grace=5.0):
    """Stop a child we started and everything it started: SIGTERM to its process group and to each descendant that
    left the group (a batch Virtuoso can set up its own group and then outlive its parent with ppid 1), SIGKILL to
    whatever still runs after ``grace`` seconds. Only this child's own processes are signalled (pid + start time),
    never a cdsXvnc it happened to start: other jobs may be using that display."""
    origin = (_proc_stat(proc.pid) or (0, 0, None))[2]
    tree, _ = _tree(proc.pid)

    def alive():
        return [pid for pid, start in tree.items() if (_proc_stat(pid) or (0, 0, None))[2] == start]

    def signal_all(sig):
        now = _proc_stat(proc.pid)
        if now is None or now[2] == origin:          # the pid was not given to a new process meanwhile
            found, shared = _tree(proc.pid)          # whatever was started since
            tree.update(found)
            if not shared:
                _kill_group(proc.pid, sig)
        for pid in alive():
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    signal_all(signal.SIGTERM)
    deadline = time.monotonic() + grace
    while alive() and time.monotonic() < deadline:
        try:
            proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass
        else:
            time.sleep(0.05)
    signal_all(signal.SIGKILL)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def reap_children(grace=5.0):
    """Terminate the process group of every run_skill child that is still running (the lock wrapper, the batch
    Virtuoso and whatever it started): SIGTERM, then SIGKILL after ``grace`` seconds. Called when the Studio closes
    and at interpreter exit, so no background Virtuoso outlives the window. Returns the number of groups signalled."""
    with _CHILDREN_LOCK:
        procs = list(_CHILDREN)
    for proc in procs:
        stop_tree(proc, grace)
        with _CHILDREN_LOCK:
            _CHILDREN.discard(proc)
    return len(procs)


atexit.register(reap_children)


class LockTimeout(TimeoutError):
    """The site sim_lock_command did not grant the lock within ``lock_timeout``."""


def workspace_mapping(workspace):
    path = Path(workspace).resolve()
    return path / 'cds.lib' if path.is_dir() else path


START_SILENCE = 120       # seconds without output, before the job begins, after which a starting Virtuoso counts as stalled
STALL_RETRIES = 2         # how often a stalled worker is started again
IDLE_CPU = 2.0            # seconds of processor time a silent worker may use and still count as stalled in its job
TIMEOUT_CAP = 10          # a native worker that keeps writing may run this many times its timeout


def _written(folder):
    """What the worker has written so far: (name, size, time) of the files in its folder."""
    out = []
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                info = entry.stat()
            except OSError:
                continue
            out.append((entry.name, info.st_size, info.st_mtime_ns))
    return sorted(out)


def _cpu_seconds(root):
    """Processor time used so far by ``root`` and everything it started that still runs."""
    total = 0
    for pid in _tree(root)[0]:
        try:
            text = Path('/proc/%d/stat' % pid).read_text()
        except OSError:
            continue
        fields = text[text.rindex(')') + 2:].split()
        total += sum(int(x) for x in fields[11:15])          # own and waited-for children, user and system
    return total / os.sysconf('SC_CLK_TCK')


def run_skill(workspace, body, folder, profile=None, timeout=180, cancel_event=None, ocean=False, lock=None,
              lock_timeout=None, idle_stall=None):
    """Run a SKILL body in a batch Virtuoso of the native runtime profile. ``lock``: an argv prefix (the site
    ``sim_lock_command``) the Virtuoso child runs under; the timeout then counts from the moment the lock is held (the
    child writes ``started`` first), not while it waits in the queue; ``lock_timeout`` (seconds, None: no limit) bounds
    that wait (LockTimeout). ``timeout`` (seconds) is the time without any new output in ``folder``: a slow worker on a
    busy host goes on while it writes, up to TIMEOUT_CAP times that value in total. Inside a ``runner.site_locked`` block that already holds the lock the child runs directly.
    The child runs in its own process group, which is killed on cancel, timeout, error or interpreter exit.

    A Virtuoso can hang while it starts. The job writes ``job.started`` first; START_SILENCE seconds without output before
    that stop the child, and it is started again in the same folder, up to STALL_RETRIES times (logs ``cadence-2.log`` ...,
    the silent ones ``stdout-stalled-1.log`` ...; ``start_retries`` in the result). The last start has the whole ``timeout``.
    ``idle_stall`` (seconds) raises WorkerStalled when a job that has begun is silent that long and uses no processor time;
    whether that job can run again is the caller's knowledge."""
    from .runner import held_lock
    if lock and held_lock():
        lock = None
    profile = load_profile(profile)
    source = workspace_mapping(workspace)
    if not source.is_file():
        raise ValueError('Workspace has no cds.lib: ' + str(source))
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    mapping = folder / 'cds.lib'
    if not mapping.exists():
        mapping.write_text('INCLUDE ' + sq(source) + '\n')
    script, driver, done = [folder / p for p in ('job.il', 'driver.il', 'job.ok')]
    if script.exists() or done.exists():
        raise FileExistsError('Native worker folder is already used: ' + str(folder))
    begun = folder / 'job.started'
    script.write_text('when(vcoOut=outfile(' + sq(begun) + ') close(vcoOut))\nvcoResult=errset(progn(\n' + body + '\n) t)\nwhen(vcoResult vcoOut=outfile(' + sq(done) + ') fprintf(vcoOut "OK") close(vcoOut))\nif(vcoResult then exit(0) else exit(1))\n')
    driver.write_text('unless(errset(load(' + sq(script) + ') t) exit(1))\n')
    executable = profile['ocean' if ocean else 'virtuoso']
    cmd = [executable, '-nograph', '-nocdsinit', '-cdslib', str(mapping), '-restore', str(driver), '-log']
    env = os.environ.copy()
    for key in list(env):
        if key.startswith('CDS_MPS_') or key in ('CDS_LIB_PATH', 'CDS_LOAD_PATH'):
            env.pop(key, None)
    env['LC_ALL'] = 'C'
    env['CDS_LOAD_ENV'] = 'CWD'
    # `virtuoso -nograph` ignores DISPLAY; without CDS_NOGRAPH_DISPLAY it shares Cadence's cdsXvnc :80 with every other
    # job of the account and dies with it (IO Error on Display "<host>:80"): give the children a private display
    from .vendored import nograph_display
    env = nograph_display.environment(env)
    setup = profile.get('environment_script')
    lines = ['set -e', 'vco_cds_set=${CDS_LIC_FILE+x}', 'vco_cds=${CDS_LIC_FILE-}', 'vco_lm_set=${LM_LICENSE_FILE+x}', 'vco_lm=${LM_LICENSE_FILE-}']
    if setup:
        lines.append('source ' + shlex.quote(setup))
    lines += ['vco_restore_var() { printf -v "$1" %s "$2"; export "$1"; }', 'if [[ "$vco_cds_set" == x ]]; then vco_restore_var CDS_LIC_FILE "$vco_cds"; fi', 'if [[ "$vco_lm_set" == x ]]; then vco_restore_var LM_LICENSE_FILE "$vco_lm"; fi']
    if profile.get('prepend_path'):
        lines.append('export PATH=' + shlex.quote(':'.join(profile['prepend_path'])) + ':"$PATH"')
    marker = folder / 'started'
    if lock:
        lines.insert(1, ': > ' + shlex.quote(str(marker)))
    wrapper = folder / 'child.sh'
    stdout, stalls = folder / 'stdout.log', 0

    def attempt(start_silence):
        """(return code, start time) of one start of the child; WorkerStalled when it hangs."""
        # a log of its own: the stopped one leaves its log and the edit lock on it behind, and they stay
        name = 'cadence-%d.log' % (stalls + 1) if stalls else 'cadence.log'
        wrapper.write_text('\n'.join(lines + ['exec ' + shlex.join(cmd + [str(folder / name)])]) + '\n')
        started = queued = progress = checked = busy = time.time()
        seen, used = None, 0.0
        with stdout.open('w') as log:
            proc = subprocess.Popen((list(lock) if lock else []) + ['/bin/bash', str(wrapper)], cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            with _CHILDREN_LOCK:
                _CHILDREN.add(proc)
            try:
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError('Native worker cancelled')
                    if lock and not marker.exists():
                        started = progress = time.time()          # still waiting for the lock: the timeout has not started
                        if lock_timeout is not None and started - queued > lock_timeout:
                            raise LockTimeout('Timed out after %d s waiting for the site sim_lock_command (%s)'
                                              % (lock_timeout, ' '.join(lock)))
                    elif time.time() - checked > min(1.0, timeout / 4):
                        checked = time.time()
                        now = _written(folder)
                        if now != seen:
                            seen, progress = now, checked
                        silent = checked - progress
                        if not begun.exists():
                            busy = checked
                            if start_silence and silent > start_silence:
                                raise WorkerStalled(folder, 'start', silent)
                        elif idle_stall:
                            spent = _cpu_seconds(proc.pid)
                            if spent - used > IDLE_CPU or not silent:
                                used, busy = spent, checked
                            if checked - busy > idle_stall:
                                raise WorkerStalled(folder, 'job', checked - busy)
                        if checked - progress > timeout or checked - started > TIMEOUT_CAP * timeout:
                            raise TimeoutError('Native worker timeout: %s after %d s (load average %.0f on %d CPUs); its files are in %s. '
                                               'On a busy host, run it again when the load is lower'
                                               % ('no new output for %d s' % timeout if checked - progress > timeout else 'not finished',
                                                  checked - started, os.getloadavg()[0], os.cpu_count() or 1, folder))
                    time.sleep(.15)
            except BaseException:
                stop_tree(proc, 5.0)            # the whole tree, also a Virtuoso that left the group; SIGKILL after 5 s
                raise
            finally:
                with _CHILDREN_LOCK:
                    _CHILDREN.discard(proc)
        return proc.returncode, started

    while True:
        # the last start, and a caller with a short timeout of its own, wait for the whole timeout
        limit = START_SILENCE if stalls < STALL_RETRIES and timeout > START_SILENCE else None
        try:
            returncode, started = attempt(limit)
            break
        except WorkerStalled as exc:
            if exc.phase != 'start' or begun.exists():
                raise
        stalls += 1
        stdout.rename(folder / ('stdout-stalled-%d.log' % stalls))
        if marker.exists():
            marker.unlink()
    if returncode or not done.exists():
        tail = stdout.read_text(errors='replace')[-5000:]
        raise NativeWorkerError(folder, returncode, tail)
    out = {'folder': str(folder), 'log': str(stdout), 'returncode': returncode, 'elapsed_seconds': time.time()-started}
    if stalls:
        out['start_retries'] = stalls
    if lock:
        out['lock'] = list(lock)
    return out


def _folder(profile, prefix):
    from . import site
    root = Path(profile.get('runtime_root') or os.environ.get('VCO_STUDIO_RUNTIME') or str(site.runs_root() / 'native'))
    return root / (prefix + '_' + uuid.uuid4().hex[:12])


def discover(workspace, profile=None, lock=None, cancel_event=None, lock_timeout=None):
    profile = load_profile(profile)
    folder = _folder(profile, 'discover')
    out = folder / 'libraries.tsv'
    body = 'o=outfile(%s)\nforeach(lib ddGetLibList()\n fprintf(o "LIB\\t%%s\\t%%s\\n" lib~>name lib~>readPath)\n foreach(cell lib~>cells foreach(view cell~>views fprintf(o "VIEW\\t%%s\\t%%s\\t%%s\\n" lib~>name cell~>name view~>name)))\n)\nclose(o)' % sq(out)
    receipt = run_skill(workspace, body, folder, profile, lock=lock, cancel_event=cancel_event, lock_timeout=lock_timeout)
    libs = {}
    for line in out.read_text().splitlines():
        p = line.split('\t')
        if p[0] == 'LIB':
            libs[p[1]] = {'name': p[1], 'path': p[2], '_cells': {}}
        elif p[0] == 'VIEW':
            libs[p[1]]['_cells'].setdefault(p[2], []).append(p[3])
    for lib in libs.values():
        lib['cells'] = [{'name': key, 'views': sorted(value)} for key, value in sorted(lib.pop('_cells').items())]
    return {'workspace': str(Path(workspace).resolve()), 'cds_lib': str(Path(workspace).resolve() / 'cds.lib'), 'libraries': sorted(libs.values(), key=lambda x:x['name']), 'profile': profile, 'receipt': receipt}


def skill_tokens(text):
    return [a or b for a,b in re.findall(r'"([^"]*)"|([^()\s]+)', text)]


def inspect_masters(workspace, selections, profile=None, lock=None, cancel_event=None):
    profile = load_profile(profile)
    folder = _folder(profile, 'masters')
    out = folder / 'masters.tsv'
    body = 'o=outfile(%s)\n' % sq(out)
    for role, selection in selections.items():
        lib, cell, view = selection['library'], selection['cell'], selection.get('view', 'symbol')
        body += '''fprintf(o "MASTER\\t%s\\n")
fprintf(o "LIBPATH\\t%%s\\n" ddGetObj(%s)~>readPath)
cv=dbOpenCellViewByType(%s %s %s "" "r")
unless(cv error("Master is unavailable"))
foreach(term cv~>terminals fprintf(o "PIN\\t%%s\\t%%s\\n" term~>name term~>direction))
cdf=cdfGetCellCDF(ddGetObj(%s %s))
when(cdf
 foreach(p cdf->parameters fprintf(o "CDF\\t%%s\\t%%s\\t%%L\\n" p->name p->paramType p->defValue) fprintf(o "CDFP\\t%%s\\t%%L\\t%%L\\n" p->name p->prompt p->units))
 sim=cdf->simInfo->spectre
 when(sim fprintf(o "SIM\\t%%L\\t%%L\\t%%L\\t%%L\\t%%L\\n" sim->componentName sim->termOrder sim->instParameters sim->propMapping sim->netlistProcedure))
)
dbClose(cv)
''' % (role, sq(lib), sq(lib), sq(cell), sq(view), sq(lib), sq(cell))
    body += 'close(o)'
    options = {'cancel_event': cancel_event} if cancel_event is not None else {}
    receipt = run_skill(workspace, body, folder, profile, lock=lock, **options)
    result, current = {}, None
    for line in out.read_text().splitlines():
        p = line.split('\t')
        if p[0] == 'MASTER':
            current = result[p[1]] = {'pins': [], 'cdf': {}, 'receipt': receipt}
        elif p[0] == 'LIBPATH':
            current['library_path']=p[1]
        elif p[0] == 'PIN':
            current['pins'].append({'name':p[1], 'direction':p[2]})
        elif p[0] == 'CDF':
            raw = '\t'.join(p[3:])
            try:
                val = json.loads(raw)
            except (ValueError, TypeError):
                val = None if raw == 'nil' else raw
            current['cdf'][p[1]] = {'type':p[2], 'default':val}
        elif p[0] == 'CDFP' and p[1] in current['cdf']:
            # prompt and units: evidence for parameter recognition (pdkparams); nil is left out
            for key, raw in (('prompt', p[2] if len(p) > 2 else 'nil'), ('units', p[3] if len(p) > 3 else 'nil')):
                if raw != 'nil':
                    current['cdf'][p[1]][key] = raw[1:-1] if raw.startswith('"') and raw.endswith('"') else raw
        elif p[0] == 'SIM':
            current['spectre'] = {'componentName':p[1].strip('"'), 'termOrder':skill_tokens(p[2]), 'instParameters':skill_tokens(p[3]), 'propMapping':p[4], 'netlistProcedure':p[5]}
    return result


PIN_ALIASES = {'d':('D','drain'), 'g':('G','gate'), 's':('S','source'), 'b':('B','bulk','SUB','SUBSTRATE'), 'p':('PLUS','P','PLUS1','A','1'), 'n':('MINUS','N','MINUS1','K','2')}
PARAM_ALIASES = {'l':('l','lr','lt','length'), 'w':('w','wr','wt','width'), 'nf':('nf','nr','fingers'), 'm':('m','mult'), 'r':('r','res'), 'c':('c','cap'), 'coupling':('coupling','k'), 'ind1':('ind1',), 'ind2':('ind2',), 'dc':('vdc','idc','dc'), 'layer':('layer','lay'), 'mimflag':('mimflag',), 'mf':('mf',)}


def _one_alias(names, aliases):
    # Exact canonical spelling takes priority; fuzzy guesses never do.
    if aliases[0] in names:
        return aliases[0]
    matches = [n for n in names if n.lower() in {x.lower() for x in aliases}]
    return matches[0] if len(matches) == 1 else None


# substrate / bulk pin of a 3-terminal passive (and the bulk of a MOS): names a CDF uses for it
BULK_PIN = re.compile(r'^(?:B|BULK|BODY|SUB|PSUB|NSUB|VSUB|SUBSTRATE|NW|NWELL|PW|PWELL|DNW)$|SUB|BULK', re.I)


def _bulk_pin(names, taken):
    """The one pin of ``names`` not in ``taken`` when it looks like a substrate / bulk pin, else None."""
    rest = [n for n in names if n not in taken]
    return rest[0] if len(rest) == 1 and BULK_PIN.search(rest[0]) else None


def extra_net(pin):
    """Proposed connection of an extra MOS terminal (shown for confirmation, never applied silently): the ground net
    of the device's cell, the one net every packaged module has. Zero bias on a well or substrate junction keeps it
    off; a different connection needs a 4-terminal device or an edited schematic."""
    return 'ground'


def resolve_binding(workspace, roles, name='binding', model_includes=None, profile=None, lock=None, cancel_event=None):
    """Read the masters of ``roles`` ({key: {library, cell, view}}) and resolve their terminals and CDF. A key is a
    global role (nmos, pmos, cap, res, ind) or a module slot 'slot@module' (modules.py: 'switch@array'), which goes
    to ``module_roles``. Each master is read once however many keys use it. A 3-terminal capacitor or resistor records
    its substrate pin as ``bulk_terminal``; a MOS with more than four terminals records ``extra_terminals`` and stays
    unresolved until the user confirms them (modules.confirm_extra)."""
    from . import cdfprobe
    from . import modules
    profile = load_profile(profile)
    unique, first = {}, {}
    for role, selection in roles.items():
        master = (selection.get('library'), selection.get('cell'), selection.get('view', 'symbol'))
        if master not in first:
            first[master] = role
            unique[role] = selection
    options = {'cancel_event': cancel_event} if cancel_event is not None else {}
    metadata = inspect_masters(workspace, unique, profile, lock=lock, **options)
    mapping = workspace_mapping(workspace)
    result = {'schema':'vco.binding.v1', 'name':name, 'workspace':str(mapping.parent), 'cds_lib':str(mapping), 'technology':None, 'model_includes':model_includes or [], 'roles':{}, 'unresolved':[], 'profile':profile}
    passive_entries = []
    for role, selection in roles.items():
        info = metadata[first[(selection.get('library'), selection.get('cell'), selection.get('view', 'symbol'))]]
        kind = modules.base_role(role)
        names = [p['name'] for p in info['pins']]
        canonical = ['d','g','s','b'] if kind in ('nmos','pmos') else ([] if kind == 'mutual' else ['p','n'])
        terminals = {key:_one_alias(names,PIN_ALIASES[key]) for key in canonical}
        bulk = None
        if kind in ('cap','res','ind') and len(names) == 3:
            bulk = _one_alias(names, PIN_ALIASES['b']) or _bulk_pin(names, set(terminals.values()))
            terminals['b'] = bulk
        extra = {}
        if kind in ('nmos','pmos') and len(names) > 4 and all(terminals.values()):
            for pin in names:
                if pin not in terminals.values():
                    extra['x_' + re.sub(r'[^a-z0-9]+', '_', pin.lower()).strip('_')] = {'pin': pin, 'net': extra_net(pin)}
            terminals.update({k: v['pin'] for k, v in extra.items()})
            result['unresolved'].append({'role': role, 'kind': 'extra_terminals', 'actual': names,
                                         'extra': {v['pin']: v['net'] for v in extra.values()},
                                         'reason': '%s has %d terminals; the Studio maps D G S B only. Extra terminals %s '
                                                   'are not mapped: confirm them (%s) or choose a 4-terminal device'
                                                   % (selection.get('cell'), len(names), ', '.join(v['pin'] for v in extra.values()),
                                                      ', '.join('%s -> %s' % (v['pin'], v['net']) for v in extra.values()))})
        for key, actual in terminals.items():
            if actual is None:
                result['unresolved'].append({'role':role, 'reason':('Third terminal of %s is not a substrate pin '
                                             '(SUB / BULK / B / PSUB / NW ...)' % selection.get('cell')) if key == 'b' and kind in ('cap','res')
                                             else 'Ambiguous or missing terminal '+key, 'actual':names})
        if set(filter(None,terminals.values())) != set(names):
            result['unresolved'].append({'role':role, 'reason':'Unmapped master terminals', 'actual':names})
        params = info['cdf']
        parameter_map = {}
        for key, aliases in PARAM_ALIASES.items():
            found = _one_alias(params, aliases)
            if found:
                parameter_map[key] = found
        sim = info.get('spectre', {})
        from . import pdkparams
        model = pdkparams.component_model(sim, params, selection.get('cell'))
        if not model:
            result['unresolved'].append({'role':role,'reason':'No Spectre componentName/model in CDF'})
        net_params = sim.get('instParameters', [])
        for key in net_params:
            if key in params:
                parameter_map.setdefault(key,key)
        props = [x for x in skill_tokens(sim.get('propMapping','')) if x != 'nil']
        for left,right in zip(props[::2], props[1::2]):
            if left in PARAM_ALIASES and right in params:
                parameter_map[left]=right
        netmap = {key:actual for key,actual in parameter_map.items() if actual in net_params}
        # CDF simInfo uses propMapping=(nil model model ...); parse pairs.
        props = [x for x in skill_tokens(sim.get('propMapping','')) if x != 'nil']
        for left,right in zip(props[::2], props[1::2]):
            for key,actual in parameter_map.items():
                if actual == right:
                    netmap[key] = left
        if kind in ('nmos', 'pmos') and 'm' not in netmap:
            # the multiplier under another Spectre name (propMapping ``multi simM``): size the field that is netlisted
            names = {n.lower() for n in pdkparams.table()['kinds']['mos']['params']['m']['names']}
            for left, right in zip(props[::2], props[1::2]):
                if left.lower() in names and right in params:
                    parameter_map['m'], netmap['m'] = right, left
                    break
        # widened recognition (data/pdk_param_aliases.json): adds canonical parameters the exact aliases above did
        # not find (fins, total width, MOM layers, resistor segments ...); never replaces one they found
        rec = pdkparams.recognize(kind, info)
        review = []
        for key, hit in rec['params'].items():
            if hit['confirm']:
                if key not in parameter_map:
                    review.append({'canonical': key, 'cdf': hit['cdf'], 'netlist': hit['netlist'],
                                   'confidence': hit['confidence'], 'evidence': hit['evidence']})
                continue
            taken = {actual for name, actual in parameter_map.items() if name != actual}   # identity pass-throughs are free
            if key not in parameter_map and hit['cdf'] not in taken:
                parameter_map[key] = hit['cdf']
                if hit['netlist'] and key not in netmap:
                    netmap[key] = hit['netlist']
        finfet = rec['finfet']
        derived = {}
        if not finfet:
            # a canonical value the CDF netlists from a callback-derived total (propMapping ``w wf``, ``mf total_m``):
            # size the per-unit field, netlist the product (pdkparams.DERIVED)
            parameter_map, netmap, derived = pdkparams.split_derived(rec['kind'], params, parameter_map, netmap,
                                                                        pdkparams.netlist_names(info))
        netlisted = set(netmap) | {k for rule in derived.values() for k in rule['product']}
        required = pdkparams.required('mos', finfet) if kind in ('nmos','pmos') else ()
        for key in required:
            if key not in netlisted:
                result['unresolved'].append({'role':role,'reason':'No verified canonical sizing mapping for '+key})
        if finfet and not isinstance(selection.get('fin'), dict) and 'w' not in netlisted:
            result['unresolved'].append({'role':role,'kind':'fin','reason':'FinFET master: fins (nfin -> %s) and fingers (nf -> %s) are '
                                         'separate; give roles.%s.fin {"parameter": "nfin", "w_per_fin": <m>} (effective '
                                         'width per fin from the PDK) so w becomes fins' % (parameter_map.get('nfin'), parameter_map.get('nf'), role)})
        if kind=='cap' and not ('c' in netlisted or 'l' in netlisted and ('w' in netlisted or 'nf' in netlisted)):
            result['unresolved'].append({'role':role,'reason':'No verified capacitance/geometry parameter mapping'})
        if kind=='res' and not ('r' in netlisted or 'l' in netlisted and 'w' in netlisted):
            result['unresolved'].append({'role':role,'reason':'No verified resistance/geometry parameter mapping'})
        inverse = {actual:key for key,actual in terminals.items()}
        netorder = [inverse[pin] for pin in sim.get('termOrder',[]) if pin in inverse]
        # a 3-terminal passive whose Spectre component has two terminals (the substrate pin is physical only): the
        # netlist leaves it out, the native schematic still wires it to ground
        if len(netorder) != len(terminals) and not (bulk and netorder and set(terminals) - set(netorder) == {'b'}):
            result['unresolved'].append({'role':role,'reason':'CDF Spectre termOrder does not cover canonical terminals'})
        seed = {key:params[actual]['default'] for key,actual in parameter_map.items() if actual in params and params[actual]['default'] is not None and key in ('l','w','nf','m','layer','mimflag','mf','r','c') and key in netlisted and key not in derived}
        netdefaults = {}
        for key in net_params:
            value=params.get(key,{}).get('default')
            if value is not None and str(value).strip() and not (isinstance(value,str) and ('Par(' in value or value in ('t','nil'))):
                netdefaults[key]=value
        entry = dict(selection, view=selection.get('view','symbol'), model=model, terminals=terminals, netlist_terminal_order=netorder, seed_parameters=seed, netlist_defaults=netdefaults, parameter_map=parameter_map, netlist_parameter_map=netmap, defaults={key:value['default'] for key,value in params.items() if value['default'] is not None}, limits={}, provenance={'source':'live OA master / effective cell CDF', 'metadata':info}, parameter_recognition={'kind': rec['kind'], 'finfet': finfet, 'params': {k: {x: v[x] for x in ('cdf', 'netlist', 'confidence', 'confirm')} for k, v in rec['params'].items()}, 'review': review})
        if kind in ('res', 'res_tail', 'cap'):
            passive_entries.append(('cap' if kind == 'cap' else 'res', entry))
        if derived:
            entry['derived_parameters'] = derived
        if bulk:
            entry['bulk_terminal'] = bulk          # wired to the ground of the device's cell (modules.tie_terminals)
        if extra:
            entry['extra_terminals'] = extra       # used only after the user confirms them (modules.confirm_extra)
        if '@' in role:
            module, slot = modules.split_key(role)
            result.setdefault('module_roles', {}).setdefault(module, {})[slot] = entry
        else:
            result['roles'][role] = entry
    cdfprobe.resolve_fields(result, passive_entries, profile, lock or 'site', cancel_event)
    if cdfprobe.fin_candidates(result):
        # fins and finger width of a FinFET master as the PDK's callbacks tie them (pdkparams.netlist_values)
        try:
            learned = cdfprobe.learn_fins(result, profile=profile, lock=lock or 'site', cancel_event=cancel_event)
        except (OSError, RuntimeError, ValueError):
            if cancel_event is not None and cancel_event.is_set():
                raise
        else:
            result = learned
            result['unresolved'] = [row for row in result['unresolved'] if row.get('kind') != 'fin'
                                    or not (modules.entry(result, row['role']) or {}).get('fin')]
    _apply_profiles(result, model_includes is None)
    result['status'] = 'unresolved' if result['unresolved'] else 'resolved'
    result['identity'] = hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()
    return result


def save_binding(binding, path):
    path = Path(path)
    with path.open('x') as stream:
        json.dump(binding,stream,indent=2,ensure_ascii=False)
    return str(path)


def _apply_profiles(binding, auto_models):
    from .common import evaluate_expression
    from .overlay import dirs as _overlay_dirs
    known=[json.loads(p.read_text()) for d in _overlay_dirs('native/profiles') for p in sorted(d.glob('pdk-*.json'))]
    models=[]
    binding['ideal_roles']={'ind':{'library':'analogLib','cell':'ind','loss':'explicit graph series/parallel resistors'},'fixed_cap':{'library':'analogLib','cell':'cap','scope':'exact fixed capacitors in graph'},'loss_res':{'library':'analogLib','cell':'res','scope':'explicit winding loss only'}}
    from .modules import entries
    for role,b in entries(binding):
        if role=='ind' and (b['library'],b['cell'])!=('analogLib','ind'):
            binding['unresolved'].append({'role':'ind','reason':'PDK magnetic master requires verified same-port inductance/loss/mutual adapter; this graph uses analogLib ind with explicit winding loss.'})
        for key,val in list(b['seed_parameters'].items()):
            try:
                b['seed_parameters'][key]=evaluate_expression(re.sub(r'(?<=\d)K$', 'k', str(val)))
            except (ValueError,TypeError,KeyError,SyntaxError):
                del b['seed_parameters'][key]
        info=b['provenance']['metadata']
        for profile in known:
            if b['library'] != profile['library'] or Path(info.get('library_path','/nonexistent')).resolve()!=Path(profile['library_path']).resolve():
                continue
            rules=profile.get('cells',{}).get(b['cell'],{})
            b['limits']=rules.get('limits',{})
            b['provenance']['domain_source']=rules.get('limits_source')
            if rules.get('limits_source'):
                domain_file=Path(rules['limits_source'])
                if not domain_file.is_absolute():
                    domain_file=ROOT/domain_file          # repository evidence (data/pdk_bindings/evidence/)
                if not domain_file.is_file():
                    binding['unresolved'].append({'role':role,'reason':'Declared model-domain evidence is missing: '+str(domain_file)})
                else:
                    b['provenance']['domain_source_sha256']=hashlib.sha256(domain_file.read_bytes()).hexdigest()
            b['provenance']['profile']=profile['name']
            models.extend(profile.get('model_includes',[]))
    if auto_models:
        binding['model_includes']=list({(m['path'],m.get('section','')):m for m in models}.values())
    if any(b['library']!='analogLib' for _r, b in entries(binding)) and not binding['model_includes']:
        binding['unresolved'].append({'role':'models','reason':'No verified model include profile; supply model_includes for selected PDK.'})
    for model in binding['model_includes']:
        if not Path(model['path']).is_file():
            binding['unresolved'].append({'role':'models','reason':'Model include missing: '+model['path']})


def main():
    import argparse
    parser=argparse.ArgumentParser(description='Read actual OA libraries/CDF and resolve device bindings')
    commands=parser.add_subparsers(dest='command',required=True)
    c=commands.add_parser('discover');c.add_argument('workspace');c.add_argument('--profile');c.add_argument('--output')
    c=commands.add_parser('resolve');c.add_argument('workspace');c.add_argument('--roles',required=True);c.add_argument('--name',default='binding');c.add_argument('--model-includes');c.add_argument('--profile');c.add_argument('--output',required=True)
    args=parser.parse_args()
    if args.command=='discover':
        result=discover(args.workspace,args.profile)
    else:
        roles=json.loads(Path(args.roles).read_text())
        includes=json.loads(Path(args.model_includes).read_text()) if args.model_includes else None
        result=resolve_binding(args.workspace,roles,args.name,includes,args.profile)
    if args.output:
        save_binding(result,args.output)
        print(json.dumps({'output':str(Path(args.output).resolve()),'status':result.get('status','discovered'),'unresolved':result.get('unresolved',[])},indent=2,ensure_ascii=False))
    else:
        print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__=='__main__':main()
