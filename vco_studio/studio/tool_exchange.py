"""The files the Studio exchanges with the other tools, per command: the ``consumes`` / ``produces`` of
``launch describe --json`` (tool contract v1.6) and the chaining table of docs/MANUAL_FLOW.md.

Tools are chained by hand: the user passes a file one tool wrote to a command (or page) of the next. An input names its
argument, an output its path. ``schema`` is the document type; files without one have a ``format``. ``launch`` commands
of the design flow that only read and write their own task directory exchange nothing.

    python -m vco_studio.studio.tool_exchange            print the table
    python -m vco_studio.studio.tool_exchange --write    update docs/MANUAL_FLOW.md
"""
from __future__ import annotations

import sys

from ..kernel.common import ROOT

FORMATS = ('cdl', 'gds', 'oa', 'spectre', 'svrf', 'touchstone', 'dspf', 'json')
DOC = ROOT / 'docs' / 'MANUAL_FLOW.md'
BEGIN, END = '<!-- exchange:begin -->', '<!-- exchange:end -->'

DESIGN = 'ds.generated'                 # a generated design directory: project, graph, binding, manifest, packaged.json, circuit.scs


def _what(name):
    return {'format': name} if name in FORMATS else {'schema': name}


def _in(name, arg, *tools, required=False, note=None, via=None):
    """``via``: the command of the other tool the Studio runs itself before it reads the file (``arg`` is then None)."""
    return dict(_what(name), arg=arg, required=required, **{'from': list(tools)}, **({'note': note} if note else {}),
                **({'via': via} if via else {}))


def _out(name, path, *tools, note=None):
    return dict(_what(name), path=path, to=list(tools), **({'note': note} if note else {}))


def _design():
    return _in(DESIGN, 'generated', 'ds', required=True)


# command (describe key): (page or button that does the same, inputs, outputs)
EXCHANGE = {
    'gui': ('Design hand-off > Open profile…', [_in('vco.run.profile.v1', '--profile', 'ds'), _in('vco.project.v2', '--project', 'ds', 'autodesign', 'user')], []),
    'generate': ('Generate',
                 [_in('vco.project.v2', 'project', 'ds', 'autodesign', 'user', required=True)],
                 [_out(DESIGN, '--output', 'layout-gen', 'lrcopt', 'autodesign', 'measure', 'ds', 'user'),
                  _out('ds.packaged.v1', '--output/packaged.json', 'layout-gen', 'rc-annot'),
                  _out('spectre', '--output/circuit.scs', 'rc-annot', 'user')]),
    'simulate': ('Advanced tools (optional) > Measure HB and noise', [_design()],
                 [_out('json', '--output/result.json', 'autodesign', 'user', note='measured result')]),
    'flow_init': (None, [_in('json', '--spec', 'user', required=True, note='spec, launch spec-fields')],
                  [_out('vco.task.v2', '--workspace/task.json', 'autodesign', 'measure', 'ds')]),
    'to_layout': ('Design hand-off > Save layout profile…',
                  [_in(DESIGN, '--design', 'ds', required=True), _in('vco.interface.v1', '--interface', 'layout-gen', 'flux')],
                  [_out('vco.run.profile.v1', '--profile-out', 'lrcopt', 'ds'),
                   _out('ds.packaged.v1', 'packaged.json beside the profile', 'layout-gen', 'rc-annot'),
                   _out('ic.artifacts.v1', 'artifacts.json beside the profile', 'icx')]),
    'schematic_cdl': ('Design hand-off > LVS source…',
                      [_in(DESIGN, 'family', 'ds', required=True),
                       _in('vco.interface.v1', '--decap-from', 'layout-gen', note='or its DECAP receipt')],
                      [_out('cdl', '--out', 'layout-gen', 'rc-annot'),
                       _out('svrf', '--out stem .lvsbox.svrf', 'layout-gen'),
                       _out('vco.layout.mos_models.v1', '--out stem .mos_models.json', 'rc-annot')]),
    'schematic_packaged': (None,
                           [_in(DESIGN, 'family', 'ds', required=True), _in('vco.interface.v1', '--interface', 'layout-gen', 'flux')],
                           [_out('ds.packaged.v1', '--out', 'layout-gen', 'rc-annot')]),
    'native_export': ('Generate',
                      [_design(), _in('vco.interface.v1', '--interface', 'layout-gen', 'flux'),
                       _in('vco.interface.v1', '--flux-interface', 'flux'),
                       _in('touchstone', '--snp', 'flux', 'user', note='Passive_TOP'),
                       _in('fmp.segleg.model.v1', '--segmented-fit', 'fmp'),
                       _in('vco.interface.v1', '--decap-from', 'layout-gen', note='or its DECAP receipt')],
                      [_out('oa', '--library/--cell', 'rc-annot', 'user'),
                       _out('ds.active_cells.v1', '--output/active-cells.json', 'rc-annot', note='split export'),
                       _out('vco.native.v2', '--output/native-receipt.json', 'ds'),
                       _out('ic.artifacts.v1', '--output/artifacts.json', 'icx')]),
    'native_netlist_post': ('Design hand-off > Post-layout netlist…',
                            [_in('vco.native.v2', 'receipt', 'ds', required=True),
                             _in('vco.interface.v1', '--interface', 'layout-gen', 'flux', required=True),
                             _in('oa', 'cells named by the receipt', 'rc-annot', required=True, note='av_extracted views'),
                             _in('rcannot.extract_list.v1', '--extraction', 'rc-annot'),
                             _in('vco.layout.leg_over_active.v1', '--leg-caps', 'layout-gen', 'lrcopt')],
                            [_out('spectre', '--output', 'rc-annot', 'ds', 'user'),
                             _out('vco.post_netlist.v1', '--output/post_netlist/post.json', 'measure', 'user'),
                             _out('ic.artifacts.v1', '--output/artifacts.json', 'icx', 'lrcopt')]),
    'postcal': ('Design hand-off > Measure codes on a netlist…',
                [_in('spectre', '--netlist', 'ds', 'rc-annot', required=True),
                 _in('json', '--frequency-guesses', 'user', required=True), _in('vco.lut.v1', '--lut', 'ds', 'autodesign'),
                 _in('vco.project.v2', '--project', 'ds')],
                [_out('json', '--output/lut-delta.json', 'user'), _out('vco.tool.status.v1', '--output/status.json', 'user')]),
    'mco_variables': ('Design hand-off > MCO variables…', [_in('vco.native.v2', 'export_dir', 'ds', required=True), _in(DESIGN, '--design', 'ds'), _in('vco.lut.v1', '--lut', 'ds', 'autodesign')],
                      [_out('ds.mco_variables.v1', '--output', 'mco')]),
    'tb': ('Advanced tools (optional) > Open VCO TB Generator', [_in('vco.project.v2', '--project', 'ds', required=True)],
           [_out('vco.tb-request.v1', '--output/handoff/tb-request.json', 'tb-gen')]),
    'bank_ac': ('Advanced tools (optional) > Measure bank admittance', [_design()],
                [_out('vco.tool-action.v1', '--output/caplab/action.json', 'ds'), _out('vco.tool-result.v1', '--output/caplab/result.json', 'ds'),
                 _out('caplab-workbook', '--output/caplab/caplab-workbook.json', 'tank-scan')]),
    'caplab_export': ('Advanced tools (optional) > Export bank workbook', [_design()],
                      [_out('vco.tool-action.v1', '--output/action.json', 'ds'), _out('vco.tool-result.v1', '--output/result.json', 'ds'),
                       _out('caplab-workbook', '--output/caplab-workbook.json', 'tank-scan')]),
    'z11': ('Advanced tools (optional) > Analyze passive port', [_design()], [_out('vco.tool-action.v1', '--output/action.json', 'user', note='record')]),
    'optimize': ('Advanced tools (optional) > Optimize current controls', [_design(), _in('json', '--variables', 'user', required=True)],
                 [_out('vco.tool-action.v1', '--output/action.json', 'user', note='record')]),
    'isf': ('Advanced tools (optional) > Open ISF Explorer', [_in('vco.project.v2', '--project', 'ds', 'user', required=True)],
            [_out('vco.tool-action.v1', '--output/explorer/action.json', 'ds'), _out('vco.tool-result.v1', '--output/explorer/result.json', 'ds')]),
    'tool_run': (None, [_in('vco.tool-action.v1', 'action', 'ds', required=True)], [_out('vco.tool-result.v1', 'result.json beside the action', 'ds')]),
    'deliver': (None, [_in('vco.task.v2', 'task', 'ds', required=True)],
                [_out('vco.delivery.v1', '--output/delivery.json', 'signoff', 'user'), _out('vco.lut.v1', '--output/lut.json', 'lrcopt', 'measure', 'ds')]),
    'passive_handoff': ('Passive structures… > Hand off to Flux for EM…',
                        [_in('vco.project.v2', 'project', 'ds', required=True), _in('vco.interface.v1', '--interface', 'layout-gen')],
                        [_out('ds.flux_handoff.v1', 'package folder in the run root', 'flux')]),
    'passive_import_snp': ('Passive structures… > Import EM result…',
                           [_in('vco.project.v2', 'project', 'ds', required=True), _in('touchstone', 'snp', 'flux', 'user', required=True),
                            _in('flux.emx.candidate.v1', '--flux-meta', 'flux'), _in('vco.interface.v1', '--interface', 'layout-gen', 'flux')],
                           [_out('vco.project.v2', 'project (updated)', 'ds')]),
    'passive_adopt': ('Passive structures… > Adopt Flux structure…',
                      [_in('vco.project.v2', 'project', 'ds', required=True), _in('flux.emx.candidate.v1', '--from', 'flux', note='this or the design'),
                       _in('tfgen.design.v2', '--from', 'flux', note='this or the candidate')],
                      [_out('vco.project.v2', 'project (updated)', 'ds')]),
    'passive_fit': ('Passive structures… > Fit EM result', [_in('vco.project.v2', 'project', 'ds', required=True), _in('fmp.segleg.model.v1', None, 'fmp', required=True, via='segleg-fit')],
                    [_out('vco.project.v2', 'project (updated)', 'ds')]),
    'pack_install': ('Structure packs > Install zip…', [_in('vco.pack.v2', 'source', 'user', 'ds', required=True)], []),
    'pack_export': ('Structure packs > Export zip…', [], [_out('vco.pack.v2', '--out', 'ds', 'user')]),
    'pdk_ids': (None, [], [_out('ic.pdk_ids.v1', '--out', 'user')]),
    'pdk_profile': (None, [], [_out('json', '--out', 'user', 'lrcopt', note='native runtime profile')]),
    'pdk_onboard': ('Library and PDK detection > Re-discover devices of the workspace (Virtuoso)', [_in('oa', '--workspace', 'pdk', 'user', note='Virtuoso workspace with the PDK library')],
                    [_out('vco.binding.v1', '--out', 'ds', 'user')]),
}


def of(command):
    """``{'consumes', 'produces'[, 'entry']}`` of a describe command; empty lists when it exchanges nothing."""
    entry, inputs, outputs = EXCHANGE.get(command, (None, [], []))
    return dict({'consumes': [dict(x) for x in inputs], 'produces': [dict(x) for x in outputs]}, **({'entry': entry} if entry else {}))


def depends():
    """Other tools and libraries the Studio uses, with the commands that need them; none is pinned but vco-shared."""
    from ..kernel.vendored import VCO_SHARED_VERSION

    def row(tool, use, version=None, optional=True):
        return {'tool': tool, 'version': version, 'commit': None, 'use': use, 'optional': optional}
    return [row('vco-shared', 'vendored: interface format, cds.lib, Touchstone, pack rules, words, desktop theme', VCO_SHARED_VERSION, False),
            row('flux', 'library: passive structure catalog and geometry checks (passive list / select / quick / adopt / handoff)'),
            row('fmp', 'started for the segmented models: passive fit, native export with schematic_fit / schematic_quick views'),
            row('tb-gen', 'started for the testbench of a design (tb, isf)'),
            row('tank-scan', 'started for the tank scan, the bank admittance and its workbook (tank-scan, bank-ac, caplab-export)'),
            row('isf', 'started for the ISF Explorer hand-off (isf)'),
            row('crescendo', 'started for the parameter search of optimize; any engine with the same interface works')]


def _cell(rows, key, place):
    out = []
    for r in rows:
        mark = ' (required)' if r.get('required') else ''
        note = ', ' + r['note'] if r.get('note') else ''
        out.append('%s: %s `%s`%s%s' % (' / '.join(r[key]), r.get('schema') or r['format'], r[place], mark, note))
    return '<br>'.join(out) or '-'


def markdown():
    from .handoff import COMMANDS
    lines = ['| Input: from, file, argument | Command and window entry | Output: to, file, path |', '|---|---|---|']
    for command, (entry, inputs, outputs) in EXCHANGE.items():
        call = _call(COMMANDS, command)
        lines.append('| %s | `%s`%s | %s |' % (_cell([x for x in inputs if not x.get('via')], 'from', 'arg'), call, '<br>' + entry if entry else '', _cell(outputs, 'to', 'path')))
    lines += ['', 'Files the Studio reads after it ran the other tool itself; nothing to pass by hand:', '']
    lines += ['- `%s` runs `%s %s` and reads `%s`' % (_call(COMMANDS, command), x['from'][0], x['via'], x.get('schema') or x['format'])
              for command, (_, inputs, _) in EXCHANGE.items() for x in inputs if x.get('via')]
    return '\n'.join(lines)


def _call(commands, command):
    return ' '.join(commands[command]['usage'].split()[:3 if command in TWO_WORDS else 2])


TWO_WORDS = ('schematic_cdl', 'schematic_packaged', 'native_export', 'native_netlist_post', 'passive_handoff', 'passive_import_snp',
             'passive_adopt', 'passive_fit', 'pack_install', 'pack_export', 'pdk_ids', 'pdk_profile', 'pdk_onboard')


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if '--write' not in args:
        print(markdown())
        return 0
    text = DOC.read_text(encoding='utf-8')
    head, rest = text.split(BEGIN)
    DOC.write_text(head + BEGIN + '\n' + markdown() + '\n' + END + rest.split(END)[1], encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
