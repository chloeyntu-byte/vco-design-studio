"""Who the automatic design is: ``./autodesign describe --json`` (tool contract v1.7), its version, and the files it
exchanges (``consumes`` / ``produces``; the chaining table of docs/AUTODESIGN_FILES.md).

    python -m vco_studio.autodesign.describe            print the chaining table
    python -m vco_studio.autodesign.describe --write    update docs/AUTODESIGN_FILES.md

This part imports the kernel and the measure layer only: it answers without Design Studio's own parts.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from ..kernel.common import ROOT, optional
from ..measure.elements import SCHEMA as LAYOUT_CONTEXT
from . import flowtable as T
from . import strategies

CONTRACT = 'vco.tool.contract.v1.7'
STATUS_SCHEMA = 'vco.tool.status.v1'
FORMATS = ('cdl', 'gds', 'oa', 'spectre', 'svrf', 'touchstone', 'dspf', 'json')
DOC = ROOT / 'docs' / 'AUTODESIGN_FILES.md'
BEGIN, END = '<!-- exchange:begin -->', '<!-- exchange:end -->'


def version():
    try:
        return (Path(__file__).with_name('VERSION')).read_text().strip()
    except OSError:
        return 'unknown'


def _what(name):
    return {'format': name} if name in FORMATS else {'schema': name}


def _in(name, arg, *tools, required=False, note=None):
    return dict(_what(name), arg=arg, required=required, **{'from': list(tools)}, **({'note': note} if note else {}))


def _out(name, path, *tools, note=None):
    return dict(_what(name), path=path, to=list(tools), **({'note': note} if note else {}))


def _task(required=True, note=None):
    return _in('vco.task.v2', '--task', 'ds', required=required, note=note)


def _status(path):
    return _out(STATUS_SCHEMA, path, 'user', 'console')


def _cmd(usage, purpose, consumes=(), produces=(), resources=(), wrapped_by=None, status=False, group=None, internal=False):
    """One command of describe. resources: the lock resources of the external tools it runs; wrapped_by 'tool': it puts
    the command wrapper in front of each external process itself."""
    row = {'usage': './autodesign ' + usage, 'purpose': purpose, 'consumes': list(consumes), 'produces': list(produces),
           'inputs': ['%s %s' % (x.get('schema') or x['format'], x['arg']) for x in consumes],
           'outputs': [x['path'] for x in produces], 'external_eda': bool(resources), 'eda': bool(resources),
           'resources': list(resources), 'wrapped_by': wrapped_by}
    if status:
        row['status'] = True
    if group:
        row['group'] = group
    if internal:
        row['internal'] = True
    return row


_FLOW = 'run the design steps with the default policy'
_STEP = 'design steps of a task: list, show, run, context, record, status, mode, artifacts, prune, init, tool'
_KB = 'knowledge: curated cards and an optional user knowledge backend'
_STATE = 'the design state of the flow'
_RUN_OUT = [_out('vco.design.state.v1', 'T/design/state.json', 'autodesign', 'user', note=_STATE),
            _out('vco.design.step.v1', 'T/design/steps/NNN-<step>/step.json', 'user'),
            _out('vco.autosize.v2', 'T/design/work/autosize.json', 'user', note='the cell record')]
_LIST = _out('ic.artifacts.v1', 'T/artifacts.json', 'icx', 'user', note='the finished artifacts, written last')
_ACCEPT = [_out('ic.results.v1', 'T/accept/results.csv', 'signoff', 'user', note='what the delivery chain measured on the frozen design'),
           _out('ic.measure.plan.v1', 'T/accept/plan.json', 'measure', note='with T/accept/bias.json'),
           _out('ic.checks.v1', 'T/accept/checks.json', 'signoff')]
_CONTEXT = _in(LAYOUT_CONTEXT, '--layout-context', 'measure', note='what a layout of the structure adds; default: a general estimate')
_SPEC = 'spec JSON (launch spec-fields)'
_EDA = ['spectre', 'virtuoso']

# describe key (the command words): the command. The test compares the keys with the argument parser.
COMMANDS = {
    'run': _cmd('run (--task T | --design D) [--until STEP] [--from STEP] [--skip STEP,...] [--use SLOT=STRATEGY] '
                '[--set cell.KEY=VALUE] [--layout-context FILE]', _FLOW,
                [_task(False, 'a task of launch flow-init; or --design'), _CONTEXT,
                 _in('vco.design.state.v1', '--design', 'autodesign', note='design directory of an autosize cell; or --task')],
                _RUN_OUT + [_out('vco.delivery.v1', 'T/delivery/delivery.json', 'signoff', 'user', note='full chain, with the delivery chain'),
                            _out('vco.lut.v1', 'T/delivery/lut.json', 'ds', 'measure', 'lrcopt', 'user', note='full chain, with the delivery chain')]
                + _ACCEPT + [_LIST, _status('T/status.json (--design: D/status.json)')],
                _EDA, 'tool', status=True),
    'ui': _cmd('ui [--task DIR] [--page task|run|results|deliver|files]',
               'the window: new task, run, results, delivery (starts the commands of this table and launch flow-init)',
               [_task(False, 'open this task; also by one of its files, for example freeze.json'), _in('vco.design.state.v1', '--task', 'autodesign', note='output directory of autosize')],
               [_out('json', 'T/spec.json', 'user', note='spec of a new task; launch flow-init reads it')]),
    'step list': _cmd('step list [--task T | --family F [--variant V]] [--chain full|design]',
                      'the flow table: stages, steps, skippable, strategy slots', [_task(False)], group=_STEP),
    'step show': _cmd('step show NAME [--task T | --family F]', 'the contract of one step', [_task(False)], group=_STEP),
    'step run': _cmd('step run [STEP] --task T [--managed] [--set KEY=VALUE] [--skip] [--rerun]',
                     'run one step (default: the next one)', [_task(note='or a design directory with a design state')],
                     _RUN_OUT[:2] + [_LIST, _status('T/status.json')], _EDA, 'tool', status=True, group=_STEP),
    'step context': _cmd('step context [STEP] --task T', 'context pack before a step', [_task()], group=_STEP),
    'step record': _cmd('step record --task T --decision D --why W', 'record a decision on a step', [_task()], group=_STEP),
    'step status': _cmd('step status --task T', 'design state summary and the next step', [_task()], group=_STEP),
    'step artifacts': _cmd('step artifacts --task T [--measure-missing]',
                           'write T/accept and T/artifacts.json of a delivered task (or a copy of one) from its records',
                           [_task()], _ACCEPT + [_LIST], ['spectre'], 'tool', group=_STEP),
    'step layout': _cmd('step layout --task T [--post RESULTS.csv] [--layout-context FILE]',
                        'the layout estimate of the chosen design beside the frequencies measured after layout',
                        [_task(), _in('ic.results.v1', '--post', 'user', note='of ./measure run --post'), _CONTEXT], group=_STEP),
    'step mode': _cmd('step mode unmanaged|managed --task T --why W', 'switch the mode (recorded)', [_task()], group=_STEP),
    'step prune': _cmd('step prune --task T [--dry-run]', 'remove step input snapshots no rerun needs', [_task()], group=_STEP),
    'step init': _cmd('step init --task T [--family F] [--chain full|design]', 'create the design state of a task', [_task()],
                      _RUN_OUT[:1], group=_STEP),
    'step tool': _cmd('step tool NAME --task T -- ARGUMENTS', 'run a local tool between steps as one step record (managed)',
                      [_task()], _RUN_OUT[1:2], _EDA, 'tool', group=_STEP),
    'autosize': _cmd('autosize --pdk P --family F --f0-ghz F0 --power-mw P --output O [--skip STEP,...] [...]',
                     'size one topology for one (PDK, f0, power cap) cell with real HB/PN runs',
                     [_in('json', '--seed-from', 'autodesign', 'user', note='lookup table results.jsonl (default: shipped)')],
                     [_out('vco.autosize.v2', 'O/autosize.json', 'user'),
                      _out('vco.design.state.v1', 'O/design/state.json', 'autodesign', 'user', note='O/design: run --design'),
                      _out('vco.design.step.v1', 'O/design/steps/NNN-<step>/step.json', 'user'), _status('O/status.json')],
                     ['spectre'], 'tool', status=True),
    'campaign': _cmd('campaign GRID --outdir O', 'run a grid of autosize cells in background workers',
                     [_in('json', 'grid', 'user', required=True, note='grid JSON')],
                     [_out('json', 'O/results.jsonl', 'autodesign', 'user', note='lookup table rows'),
                      _out('vco.autosize.v2', 'O/cells/<key>/autosize.json', 'user')], ['spectre'], 'tool'),
    'campaign-worker': _cmd('campaign-worker GRID --outdir O --key K', 'internal: one worker process of campaign',
                            [_in('json', 'grid', 'autodesign', required=True, note='grid.json written by campaign')],
                            [_out('json', 'O/results.jsonl', 'autodesign', 'user')], ['spectre'], 'tool', internal=True),
    'ratio-design': _cmd('ratio-design GENERATED... --output O [--knobs D,L]', '2f bank ratio design on measured designs (AC only)',
                         [_in('ds.generated', 'generated', 'ds', 'user', required=True, note='each with sim/result.json')],
                         [_out('vco.project.v2', 'O/project_ratio.json', 'ds', 'user'),
                          _out('json', 'O/ratio_design.json', 'user')], ['spectre'], 'tool'),
    'select': _cmd('select (--spec S | --task T | --pdk P --frequency-ghz F --power-mw P)',
                   'rank structures for a spec from the measured lookup table',
                   [_in('json', '--spec', 'user', note=_SPEC), _task(False)]),
    'seed': _cmd('seed --family F (--spec S | --task T) --output P', 'a project sized from the nearest measured design',
                 [_in('json', '--spec', 'user', note=_SPEC), _task(False)],
                 [_out('vco.project.v2', '--output', 'ds', 'user')]),
    'table': _cmd('table [--pdk P] [--results R] [--format F] [--output O]', 'print the measured lookup table',
                  [_in('json', '--results', 'autodesign', 'user', note='results.jsonl (default: shipped)')],
                  [_out('json', '--output', 'user', note='markdown or CSV with --format')]),
    'plan': _cmd('plan --spec S [--family F] [--output O]', 'hand plan: power, gm, Rp, Q, L, C and bank',
                 [_in('json', '--spec', 'user', required=True, note=_SPEC)], [_out('json', '--output', 'user')]),
    'recipe': _cmd('recipe [--family F [--variant V]] [--markdown [--output O]]',
                   'design flow of a structure (common steps + its design recipe), or of every structure as markdown'),
    'kb cards': _cmd('kb cards [--stage S] [--symptom C] [--task T]', 'find curated cards', [_task(False)], group=_KB),
    'kb show': _cmd('kb show ID', 'show a card or knowledge record', group=_KB),
    'kb search': _cmd('kb search QUERY [--task T]', 'search the user knowledge backend', [_task(False)], group=_KB),
    'kb check': _cmd('kb check', 'validate all curated cards', group=_KB),
    'diagnose-result': _cmd('diagnose-result RESULT --spec S', 'diagnosis codes and cards for one result.json',
                            [_in('json', 'result', 'ds', 'user', required=True, note='result.json of a measured design'),
                             _in('json', '--spec', 'user', required=True, note=_SPEC)]),
    'evidence-query': _cmd('evidence-query [--index I] [--bands B] [--pdk P] [--frequency-hz F] [--power-mw P]',
                           'measured points near a condition',
                           [_in('vco.evidence-point.v1', '--index', 'autodesign', 'user', note='default: site evidence_indexes'),
                            _in('json', '--bands', 'user')]),
    'evidence-point': _cmd('evidence-point RESULT --pdk P --output O', 'one measured result.json as an evidence point line',
                           [_in('json', 'result', 'ds', 'user', required=True, note='result.json of a measured design')],
                           [_out('vco.evidence-point.v1', '--output', 'autodesign', 'user')]),
}


def _probe(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a probe never fails describe
        return {'available': False, 'reason': '%s: %s' % (type(exc).__name__, exc)}


def _probe_spectre():
    from ..kernel import site
    path = site.spectre()
    return {'available': bool(path), 'path': str(path) if path else None}


def _probe_tool(name):
    from ..measure import tools
    return {'available': True, 'path': str(tools.root(name))}


def _blocks():
    """The installed structures the flow can design (those with a design recipe: recipes.py) and the bound PDKs."""
    from ..kernel import pdkreg
    from . import recipes
    return [{'block': 'vco', 'structures': ['%s/%s' % row for row in recipes.structures()], 'pdks': pdkreg.ids()}]


def _depends(commit):
    from ..kernel.site import version as studio_version
    from ..kernel.vendored import VCO_SHARED_VERSION

    def row(tool, use, version=None, commit=None, optional=True):
        return {'tool': tool, 'version': version, 'commit': commit, 'use': use, 'optional': optional}
    return [row('vco-shared', 'vendored: interface format, pack rules, words', VCO_SHARED_VERSION, optional=False),
            row('ds', 'library, same checkout: kernel (catalog, generator, simulator, PDK bindings) and measure layer',
                studio_version(), commit, optional=False),
            row('ds', 'library, same checkout: delivery chain (vco_studio/delivery), the steps after the cell design of the '
                      'full chain; without it they block', studio_version(), commit),
            row('tb-gen', 'testbench of the delivery chain and the named tests of the measure layer; structures with '
                          'common-mode modes need 1.5.1 for the second-harmonic tests', '>=1.5.1'),
            row('tank-scan', 'tank scan of the presize step and every loop gain of the flow; the time limit and the solver ledger need API 1.3',
                '>=1.3')]


def _has(name):
    """Is the module ``vco_studio.<name>`` installed? Looked up only: importing a window would need Tk."""
    from importlib.util import find_spec
    try:
        return find_spec('vco_studio.' + name) is not None
    except ModuleNotFoundError:
        return False


def _capabilities():
    chain = optional('delivery.chain')
    return {'measurement_backends': {
                'spectre': dict(_probe(_probe_spectre), implemented=True),
                'maestro': {'implemented': False, 'available': False,
                            'reason': 'the measure layer runs named tests with the spectre backend only'}},
            'delivery_chain': {'installed': chain is not None},
            'design_studio': {'installed': _has('studio.ui')},
            'tools': {name: _probe(lambda name=name: _probe_tool(name)) for name in ('tbgen', 'caplab')},
            # built-in strategies; a structure pack may register more (provides.hooks)
            'strategy_slots': {slot: strategies.registered(slot) for slot in strategies.SLOTS + strategies.COMPONENTS},
            # the replaceable parts of a design (slots[] of packaged.json) and the implementations the flow can design
            'component_slots': {slot: strategies.describe_parts(slot) for slot in strategies.COMPONENTS},
            'status_file': [k for k, v in COMMANDS.items() if v.get('status')]}


def describe():
    """``./autodesign describe --json``."""
    from ..kernel.cliutil import COMMAND_WRAPPER_ENV
    from ..kernel.receiptio import producer
    from ..kernel import site
    who = producer()
    blocks = _blocks()
    commands = {k: {x: y for x, y in v.items() if x not in ('group', 'internal')} for k, v in COMMANDS.items()}
    wrapper = os.environ.get(COMMAND_WRAPPER_ENV)
    return {
        'tool': 'autodesign', 'name': 'VCO Automatic Design', 'version': version(), 'commit': who.get('commit'),
        'dirty': who.get('dirty'), 'contract': CONTRACT, 'contract_revision': '1.7',
        'blocks': blocks, 'kinds': ['autodesign'], 'depends': _depends(who.get('commit')), 'commands': commands,
        'stages': [{'id': s['id'], 'label': s['zh'], 'label_en': s['en'], 'kind': 'sim', 'role': s['role'], 'command': 'run',
                    'steps': list(s['steps'])} for s in T.stages('full')],
        'pages': ['task', 'run', 'results', 'deliver', 'files'],
        # the artifacts the window shows, and the command that opens it on one
        'open': [{'kind': kind, 'argv': ['ui', '--page', 'deliver', '--task', '{path}']} for kind in ('freeze', 'delivery')],
        'requires': {'profile_fields': []},
        'capabilities': _capabilities(),
        'exit_codes': {'0': 'done', '1': 'failed (including a failed measurement and a solver timeout)',
                       '2': 'invalid input or missing dependency', '3': 'cancelled (SIGTERM, control/cancel, Ctrl-C)'},
        'resources': sorted({r for v in commands.values() for r in v['resources']}),
        'status': {'schema': STATUS_SCHEMA, 'heartbeat_s': 5,
                   'files': {'autosize': '<--output>/status.json', 'run': '<--task or --design>/status.json',
                             'step run': '<--task>/status.json'},
                   'cancel': ['SIGTERM to pgid', '<folder of status.json>/control/cancel']},
        'command_wrapper': {'option': '--command-wrapper', 'env': COMMAND_WRAPPER_ENV,
                            'site_fallback': 'sim_lock_command', 'wraps': ['spectre', 'virtuoso'],
                            'placeholders': ['{resource}', '{library}'],
                            'active': 'option or env' if wrapper is not None else
                                      ('site' if site.load().get('sim_lock_command') else None)},
    }


def _cell(rows, key, place):
    out = []
    for r in rows:
        mark = ' (required)' if r.get('required') else ''
        note = ', ' + r['note'] if r.get('note') else ''
        out.append('%s: %s `%s`%s%s' % (' / '.join(r[key]), r.get('schema') or r['format'], r[place], mark, note))
    return '<br>'.join(out) or '-'


def markdown():
    """The chaining table: every command that reads or writes a file."""
    lines = ['| Input: from, file, argument | Command | Output: to, file, path |', '|---|---|---|']
    for name, row in COMMANDS.items():
        if (row['consumes'] or row['produces']) and not row.get('internal'):
            lines.append('| %s | `%s` | %s |' % (_cell(row['consumes'], 'from', 'arg'), './autodesign ' + name,
                                                 _cell(row['produces'], 'to', 'path')))
    return '\n'.join(lines)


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
