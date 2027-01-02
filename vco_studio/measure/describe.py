"""Who the measure layer is: ``./measure describe --json`` (tool contract v1.7), its version and what it needs
(``./measure check``).  Imports the kernel only: it answers without the other parts of Design Studio."""
from __future__ import annotations

import os
from pathlib import Path

from ..kernel.common import optional
from . import bias, plan, postnet, stability
from .elements import SCHEMA
from .scan import TSL_CONTROL
from .tb import TBGEN_OVERSAMPLE, TBGEN_POST

CONTRACT = 'vco.tool.contract.v1.7'
STATUS_SCHEMA = 'vco.tool.status.v1'
NEEDS = {'tbgen': TBGEN_OVERSAMPLE, 'caplab': TSL_CONTROL}


def version():
    try:
        return Path(__file__).with_name('VERSION').read_text().strip()
    except OSError:
        return 'unknown'


def _in(name, arg, *tools, required=False, note=None):
    return dict({'schema': name}, arg=arg, required=required, **{'from': list(tools)}, **({'note': note} if note else {}))


def _out(name, path, *tools, note=None):
    return dict({'schema': name}, path=path, to=list(tools), **({'note': note} if note else {}))


def _cmd(usage, purpose, consumes=(), produces=(), resources=(), status=False):
    row = {'usage': './measure ' + usage, 'purpose': purpose, 'consumes': list(consumes), 'produces': list(produces),
           'inputs': ['%s %s' % (x['schema'], x['arg']) for x in consumes], 'outputs': [x['path'] for x in produces],
           'external_eda': bool(resources), 'eda': bool(resources), 'resources': list(resources),
           'wrapped_by': 'tool' if resources else None}
    if status:
        row['status'] = True
    return row


COMMANDS = {
    'run': _cmd('run --plan P --design GEN [--post DIR] --out O [--view V] [--bias FILE] [--dry-run]',
                'carry out a measurement plan on a design, with --post on its post-layout netlist as well',
                [_in(plan.SCHEMA, '--plan', 'ds', 'autodesign', 'measure', 'user', required=True),
                 _in('ds.generated', '--design', 'ds', required=True, note='generated design directory'),
                 _in(postnet.SCHEMA, '--post', 'ds', 'lrcopt', note='the folder post_netlist of native netlist-post'),
                 _in(bias.SCHEMA, '--bias', 'measure', note='bias of an earlier run on the design')],
                [_out('ic.results.v1', 'O/results.csv', 'signoff', 'user', note='with O/results.manifest.json'),
                 _out(bias.SCHEMA, 'O/bias.json', 'measure', 'user'),
                 _out('ic.artifacts.v1', 'O/artifacts.json', 'icx'), _out(STATUS_SCHEMA, 'O/status.json', 'user', 'console')],
                ['spectre'], status=True),
    'stability': _cmd('stability --design GEN [--post DIR] --out O [--codes C,C] [--f-max-ghz F]',
                      'does the design start at the tank frequency or in a parasitic mode far above it: pass, review or fail',
                      [_in('ds.generated', '--design', 'ds', required=True, note='generated design directory'),
                       _in(postnet.SCHEMA, '--post', 'ds', 'lrcopt', note='checked instead of the schematic')],
                      [_out(stability.SCHEMA, 'O/stability.json', 'icx', 'user')], ['spectre']),
    'layout-context': _cmd('layout-context --elements FILE --design GEN --post DIR -o FILE [--f-ghz F]',
                           'check a table of parasitic elements against a design and add the inductance between the contacts '
                           'of its tank',
                           [_in(SCHEMA, '--elements', 'rc-annot', 'lrcopt', 'user', required=True,
                                note='element table of the annotated extraction'),
                            _in('ds.generated', '--design', 'ds', required=True, note='generated design directory'),
                            _in(postnet.SCHEMA, '--post', 'ds', 'lrcopt', required=True)],
                           [_out(SCHEMA, '--output', 'autodesign', 'user'),
                            _out('ic.artifacts.v1', '<folder of --output>/artifacts.json', 'icx'),
                            _out(STATUS_SCHEMA, '<folder of --output>/status.json', 'user', 'console')],
                           status=True),
    'plan': _cmd('plan (--task T [--code-table LUT] | --smoke --design GEN) [-o FILE]',
                 'the standard plan of a frozen task, or the cheapest one that tells whether a netlist of a design works',
                 [_in('vco.task.v2', '--task', 'ds', note='with freeze.json; or --smoke with --design'),
                  _in('ds.generated', '--design', 'ds', note='generated design directory, with --smoke'),
                  _in(plan.TABLE_SCHEMA, '--code-table', 'autodesign', 'ds', note='default T/delivery/lut.json')],
                 [_out(plan.SCHEMA, '--output', 'measure', 'lrcopt', 'user', note='the rows of a smoke plan have the fidelity smoke')]),
    'check': _cmd('check', 'are the tools, their versions and the site ready to measure?'),
    'describe': _cmd('describe --json', 'this description'),
}


def readiness():
    """{'ready', 'items': [{'name', 'ok', 'version', 'needs', 'path' | 'reason'}]}: the tools with their versions, the
    request builder of Design Studio, the solver and the site.  Licences are not asked for; nothing starts."""
    from ..kernel import site
    from . import tools
    items = []
    for name, minimum in NEEDS.items():
        row = {'name': name, 'title': tools.TITLES[name], 'needs': '>=' + minimum}
        try:
            found = tools.identity(name)
            row.update(version=found['version'], path=found['root'], ok=tools.at_least(found['version'], minimum))
            if not row['ok']:
                row['reason'] = 'version %s or newer is needed' % minimum
            if name == 'tbgen':
                row['post_layout'] = tools.at_least(found['version'], TBGEN_POST)
        except Exception as exc:  # noqa: BLE001 - a probe says what is wrong, it does not fail
            row.update(ok=False, reason=str(exc)[:300])
        items.append(row)
    builder = optional('studio.tb_launch') is not None
    items.append(dict({'name': 'request_builder', 'title': 'testbench request of a design (Design Studio)', 'ok': builder},
                      **({} if builder else {'reason': 'vco_studio/studio is not installed'})))
    spectre = site.spectre()
    ok = bool(spectre) and os.path.exists(str(spectre))
    items.append(dict({'name': 'spectre', 'ok': ok}, **({'path': str(spectre)} if ok else {'reason': 'site profile spectre: %s' % spectre})))
    items.append({'name': 'site', 'ok': True, 'sim_parallel': site.load().get('sim_parallel'),
                  'sim_lock_command': site.load().get('sim_lock_command')})
    return {'tool': 'measure', 'version': version(), 'ready': all(row['ok'] for row in items), 'items': items}


def _depends(commit):
    from ..kernel.site import version as studio_version
    from ..kernel.vendored import VCO_SHARED_VERSION

    def row(tool, use, found=None, commit=None, optional=False):
        return {'tool': tool, 'version': found, 'commit': commit, 'use': use, 'optional': optional}
    return [row('vco-shared', 'vendored: words, artifact list', VCO_SHARED_VERSION),
            row('ds', 'library, same checkout: kernel (generator, PDK bindings, site) and the testbench request of a design',
                studio_version(), commit),
            row('tb-gen', 'every named test; %s for a post-layout netlist' % TBGEN_POST, '>=' + TBGEN_OVERSAMPLE),
            row('tank-scan', 'TANK_SCAN and STARTUP_GAIN', '>=' + TSL_CONTROL, optional=True)]


def _blocks():
    from ..kernel import catalog, pdkreg
    return [{'block': 'vco', 'structures': ['%s/%s' % (f['id'], v['id']) for f in catalog.list_studio_families() for v in f['variants']],
             'pdks': pdkreg.ids()}]


def describe():
    """``./measure describe --json``."""
    from ..kernel import site
    from ..kernel.cliutil import COMMAND_WRAPPER_ENV
    from ..kernel.receiptio import producer
    from . import results
    who = producer()
    wrapper = os.environ.get(COMMAND_WRAPPER_ENV)
    return {'tool': 'measure', 'name': 'VCO measurement entry', 'version': version(), 'commit': who.get('commit'), 'dirty': who.get('dirty'),
            'contract': CONTRACT, 'contract_revision': '1.7', 'blocks': _blocks(), 'kinds': [], 'depends': _depends(who.get('commit')),
            'commands': COMMANDS, 'stages': [{'id': 'measure', 'label': 'Measurements of a plan', 'kind': 'sim', 'role': 'measure', 'command': 'run'}],
            'pages': [], 'open': [], 'requires': {'profile_fields': []},
            'capabilities': {'backends': ['spectre'], 'tests': list(plan.TESTS), 'post_layout_tests': list(postnet.TESTS),
                             'vocabulary': results.VOCABULARY, 'request_builder': optional('studio.tb_launch') is not None, 'status_file': ['run', 'layout-context']},
            'exit_codes': {'0': 'every point measured (whether the design is good enough is not judged)', '1': 'a point failed',
                           '2': 'invalid input or missing dependency', '3': 'cancelled (SIGTERM, control/cancel, Ctrl-C)'},
            'resources': ['spectre'],
            'status': {'schema': STATUS_SCHEMA, 'heartbeat_s': 5,
                       'files': {'run': '<--out>/status.json', 'layout-context': '<folder of --output>/status.json'},
                       'cancel': ['SIGTERM to pgid', '<--out>/control/cancel']},
            'command_wrapper': {'option': '--command-wrapper', 'env': COMMAND_WRAPPER_ENV, 'site_fallback': 'sim_lock_command',
                                'wraps': ['spectre'], 'placeholders': ['{resource}', '{library}'],
                                'active': 'option or env' if wrapper is not None else ('site' if site.load().get('sim_lock_command') else None)}}
