"""The post-layout netlist as a device under test (``native netlist-post``): a folder with

* ``dut.scs``: subcircuit definitions only. The last one has the name and the ports, in their order, of the design's
  ``graph.json``; it holds what the netlister writes at the top level (Active_TOP, Passive_TOP). No model include, no
  options, no parameters of the design: a design parameter used in a cell is written into that cell with its value.
* the Touchstone file of the Passive, when it is an S-parameter model, named without a folder in ``dut.scs``. A
  program that copies the text of ``dut.scs`` elsewhere makes the name absolute first (:func:`absolute_files`).
* ``post.json`` (``vco.post_netlist.v1``): ``layout_id`` (the hash over the files that are simulated,
  :func:`simulated_files`; not over post.json), subcircuit, ports, design identity, nport files and their port order, the
  model files with their sections, and the sections of the other process corners.

``dut.scs`` holds no date and no folder name, so the same extraction gives the same bytes.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import legcaps
from .common import optional, sha256, write_json
from .vendored import artifacts

SCHEMA = 'vco.post_netlist.v1'
FOLDER = 'post_netlist'
CORNERS = ('ss', 'ff', 'sf', 'fs')

_SUBCKT = re.compile(r'\s*subckt\s+(\S+)')
_ENDS = re.compile(r'\s*ends\b')
_INSTANCE = re.compile(r'\s*([^\s()]+)\s*\(([^)]*)\)\s*(\S+)')
_BIT = re.compile(r'([A-Za-z]\w*)\\?<(\d+)\\?>')
_NPORT_FILE = re.compile(r'(\bnport\b(?:[^\n\\]|\\\n|\\[^\n])*?\bfile\s*=\s*)("[^"\n]*"|[^\s"]+)')
_INCLUDE = re.compile(r'(?m)^\s*include\s+"([^"]+)"(?:\s+section\s*=\s*(\S+))?\s*$')


def _statements(text):
    """The statements of a netlist (each with its continuation lines), without comment lines and empty lines."""
    rows, open_row = [], False
    for line in text.splitlines():
        if not open_row and (not line.strip() or line.lstrip().startswith('//')):
            continue
        if open_row:
            rows[-1] += '\n' + line
        else:
            rows.append(line)
        open_row = line.endswith('\\')
    return rows


def _split(text):
    """([subcircuit: list of statements], [statement at the top level])."""
    cells, top, current = [], [], None
    for row in _statements(text):
        if _SUBCKT.match(row):
            if current is not None:
                raise ValueError('nested subcircuit in the post-layout netlist: ' + row.split('\n')[0])
            current = [row]
        elif current is None:
            top.append(row)
        else:
            current.append(row)
            if _ENDS.match(row):
                cells.append(current)
                current = None
    if current is not None:
        raise ValueError('subcircuit without ends in the post-layout netlist: ' + current[0].split('\n')[0])
    return cells, top


def _with_parameters(cell, parameters):
    """The cell with the design parameters it uses declared at their value."""
    body = '\n'.join(cell[1:])
    own = {name for row in cell[1:] if re.match(r'\s*parameters\b', row) for name in re.findall(r'(\w+)\s*=', row)}
    used = [name for name in parameters if name not in own and re.search(r'(?<![\w.])%s(?!\w)' % re.escape(name), body)]
    if used:
        cell = [cell[0], 'parameters ' + ' '.join('%s=%s' % (name, parameters[name]) for name in used)] + cell[1:]
    return cell, used


def _wrapper(top, name, ports):
    """The top-level instances as the subcircuit ``name`` of the design; bus members (``MAIN\\<3\\>``) get the port
    names of the design (``MAIN_B3``)."""
    rows, nets = [], set()
    for row in top:
        flat = row.replace('\\\n', ' ')
        found = _INSTANCE.match(flat)
        if not found:
            raise ValueError('statement at the top level of the post-layout netlist that is not an instance: '
                             + ' '.join(flat.split())[:120])

        def port(match):
            bit = '%s_B%s' % match.groups()
            return bit if bit in ports else match[0]
        inner = _BIT.sub(port, found[2]).split()
        nets.update(inner)
        rows.append('    %s (%s)%s' % (found[1], ' '.join(inner), ' ' + ' '.join(flat[found.end(2) + 1:].split())))
    missing = [p for p in ports if p not in nets]
    if missing:
        raise ValueError('the post-layout netlist has no net for the design ports: ' + ', '.join(missing))
    return ['subckt %s %s' % (name, ' '.join(ports))] + rows + ['ends ' + name], sorted(nets - set(ports) - {'0'})


def _files(text, source, output):
    """The text with its Touchstone files copied beside it and named without a folder, and their records."""
    rows, taken = [], {}

    def move(match):
        path = Path(match[2].strip('"'))
        path = (path if path.is_absolute() else source / path).resolve(strict=True)
        if path not in taken:
            name = path.name
            if name in taken.values():
                name = '%s_%d%s' % (path.stem, len(taken), path.suffix)
            taken[path] = name
            shutil.copyfile(path, output / name)
            rows.append({'file': name, 'sha256': sha256(output / name)})
        return '%s"%s"' % (match[1], taken[path])
    return _NPORT_FILE.sub(move, text), rows


def absolute_files(text, folder):
    """``dut.scs`` text for use outside its folder: Touchstone files named with their full path."""
    def full(match):
        path = Path(match[2].strip('"'))
        return match[1] + '"%s"' % (path if path.is_absolute() else Path(folder).resolve() / path)
    return _NPORT_FILE.sub(full, text)


def _corners(includes):
    """({corner: includes}, {corner: reason}) from the sections the model files have (measure.pvtcond)."""
    rules = optional('measure.pvtcond')
    if rules is None:
        return {}, {corner: 'the measurement layer is not installed' for corner in CORNERS}
    known, missing, inventory = {}, {}, {}
    for corner in CORNERS:
        try:
            found = rules.derive_corner({'model_includes': includes}, corner, inventory)
        except (OSError, ValueError) as exc:
            missing[corner] = str(exc)
            continue
        if found['status'] == 'supported':
            known[corner] = found['model_includes']
        else:
            missing[corner] = 'no section for ' + ', '.join(sorted({str(m['original']) for m in found['missing']}))
    return known, missing


def simulated_files(record):
    """The files of the folder that make the simulated circuit: ``dut.scs`` and its Touchstone files."""
    return [record['dut']['file']] + [row['file'] for row in record['nport']]


def write(netlist, output, graph, design, *, nport=None, em_status=None, extraction=None, leg_caps=None):
    """Write the folder from the netlister's ``netlist`` and the ``input.scs`` beside it. ``graph``: the graph of the
    design (name, ports, parameters); ``design``: its identity; ``nport``: port order and reference of the Passive
    model; ``leg_caps``: (checked file, cell it belongs in, what was compared) of legcaps.py. Returns post.json as a dict."""
    netlist, output = Path(netlist), Path(output)
    configured = netlist.with_name('input.scs')
    includes = [dict(path=p, **({'section': s} if s else {})) for p, s in _INCLUDE.findall(configured.read_text())
                if Path(p).name != 'netlist']
    cells, top = _split(netlist.read_text())
    name, ports = graph['name'], [p['name'] for p in graph['ports']]
    names = [_SUBCKT.match(c[0])[1] for c in cells]
    if name in names:
        raise ValueError('the post-layout netlist already has a subcircuit named like the design: ' + name)
    added = None
    if leg_caps:
        given, active, compared = leg_caps
        if active not in names:
            raise ValueError('the post-layout netlist has no cell %s for the leg capacitances' % active)
        k = names.index(active)
        cells[k], added = legcaps.add(cells[k], given, legcaps.tied(cells, top, active))
        added['identity'] = compared
    written = {}
    for i, cell in enumerate(cells):
        cells[i], used = _with_parameters(cell, graph.get('parameters') or {})
        written.update({key: graph['parameters'][key] for key in used})
    wrapper, inner = _wrapper(top, name, ports)
    output.mkdir(parents=True)
    text = '\n\n'.join('\n'.join(cell) for cell in cells + [wrapper]) + '\n'
    text, files = _files('simulator lang=spectre\n\n' + text, netlist.parent, output)
    (output / 'dut.scs').write_text(text)
    corners, missing = _corners(includes)
    for row in files:
        row.update(port_order=list((nport or {}).get('port_order') or []), reference=(nport or {}).get('reference'))
    record = {'schema': SCHEMA,
              'dut': {'file': 'dut.scs', 'sha256': sha256(output / 'dut.scs'), 'subckt': name, 'ports': ports,
                      'internal_nets': inner, 'cells': names},
              'design': design, 'parameters_written': written, 'em_status': em_status, 'nport': files,
              'models': includes, 'pvt': {'nominal': {'corner': 'tt'}, 'process': corners}, 'corners_missing': missing,
              'extraction': extraction or {'corner': None}}
    if added:
        record['leg_caps'] = added
    record['layout_id'] = artifacts.files_hash(artifacts.listing(output, simulated_files(record)))
    write_json(output / 'post.json', record)
    return record


def extraction_record(path, cell):
    """What ``post.json`` keeps of rc-annot's extraction list: who extracted, from which geometry and at which
    parasitic corner: {name, source, rules_sha256} of the extraction of ``cell`` (Active_TOP), ``name`` None with the reason in
    ``source``; None altogether when the list has none for the cell (unknown, not typical)."""
    data = json.loads(Path(path).read_text())
    top = next((s for s in data.get('scopes') or [] if s.get('cell') == cell), {})
    return {'corner': top.get('corner'), 'producer': data.get('producer'), 'fingerprint': {
        k: v for k, v in (top.get('fingerprint') or {}).items() if k != 'gds'}, 'sha256': sha256(path)}
