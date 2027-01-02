"""The commands of the measure layer: ``./measure run | plan | check | describe`` (the same as ``launch measure ...``)."""
import sys
from pathlib import Path

from ..kernel.cliutil import EXIT_ERROR, EXIT_INVALID, EXIT_OK, _positive_float
from ..kernel.common import write_json

COMMAND = 'measure run'
VIEWS = {'schematic': ('schematic',), 'extracted': ('extracted',), 'both': ('schematic', 'extracted')}


def cli_register(sub):
    m = sub.add_parser('measure', help='measure a design by a plan, before and after layout (./measure is the same)')
    s = m.add_subparsers(dest='measure_command', required=True)
    r = s.add_parser('run', help='carry out a measurement plan on a design; writes results.csv, bias.json, status.json, artifacts.json')
    r.add_argument('--plan', required=True, help='measurement plan (ic.measure.plan.v1)')
    r.add_argument('--design', required=True, help='generated design directory')
    r.add_argument('--post', help='post-layout netlist package of the design (post_netlist of native netlist-post): measured as well')
    r.add_argument('--out', required=True, help='output folder; a run asked again takes finished points from it')
    r.add_argument('--view', choices=sorted(VIEWS), help='default: schematic; with --post both, or extracted when the plan names a '
                                                         'bias record')
    r.add_argument('--bias', help='bias record of an earlier run on the design (its bias.json); default: the one the plan names, '
                                  'then only the post-layout netlist is measured, else the one in --out')
    r.add_argument('--timeout', type=_positive_float, help='limit of one solver process in seconds (default 1800; post-layout 10800)')
    r.add_argument('--parallel', type=int, help='points running at the same time (default: site sim_parallel)')
    r.add_argument('--dry-run', action='store_true', help='check everything and list the points; no solver')
    x = s.add_parser('layout-context', help='check a table of parasitic elements against a design and add the inductance '
                                            'between the contacts of its tank (ic.layout_context.v1); no solver')
    x.add_argument('--elements', required=True, help='element table of the annotated extraction')
    x.add_argument('--design', required=True, help='generated design directory')
    x.add_argument('--post', required=True, help='post-layout netlist package of the design (with the S-parameters)')
    x.add_argument('-o', '--output', required=True, help='the file to write; its folder takes status.json and artifacts.json')
    x.add_argument('--f-ghz', type=_positive_float, help='frequency of the inductances (default: design centre)')
    h = s.add_parser('stability', help='does the design start at the tank frequency or in a parasitic mode far above it? '
                                       '(start-up transient and small-signal modes up to 90 GHz)')
    h.add_argument('--design', required=True, help='generated design directory')
    h.add_argument('--post', help='post-layout netlist package of the design (post_netlist of native netlist-post): checked instead '
                                  'of the schematic')
    h.add_argument('--out', required=True, help='output folder: stability.json, and the points; finished start-up transients are taken from it, nothing in it is replaced')
    h.add_argument('--codes', help='main codes, comma separated (default: lowest, middle, highest)')
    h.add_argument('--f-max-ghz', type=_positive_float, default=90.0, help='end of the small-signal sweep; not above the band of the S-parameters '
                                                                          '(default 90)')
    h.add_argument('--timeout', type=_positive_float, default=10800, help='limit of one solver process in seconds (default 10800)')
    h.add_argument('--parallel', type=int, help='codes running at the same time (default: site sim_parallel)')
    p = s.add_parser('plan', help='the standard measurement plan of a frozen task, or the smoke plan of a design')
    p.add_argument('--task', help='task folder with freeze.json and delivery/lut.json')
    p.add_argument('--smoke', action='store_true', help='the cheapest plan that tells whether a netlist of the design works: the frequency at '
                                                        'the lowest, middle and highest code; its results are no acceptance data')
    p.add_argument('--design', help='generated design directory (with --smoke)')
    p.add_argument('--code-table', help='code table (vco.lut.v1; default T/delivery/lut.json)')
    p.add_argument('-o', '--output', help='write the plan here (default: print it)')
    c = s.add_parser('check', help='are the tools and the site ready to measure?')
    c.add_argument('--json', action='store_true', help='accepted for the tool contract; the output is JSON')
    d = s.add_parser('describe', help='the tool self-description')
    d.add_argument('--json', action='store_true', help='accepted for the tool contract; the output is JSON')


def cli_dispatch(args):
    if args.command != 'measure':
        return None
    return {'run': _run, 'layout-context': _layout_context, 'stability': _stability, 'plan': _plan, 'check': _check, 'describe': _describe}[args.measure_command](args)


def _describe(_args):
    from . import describe
    return describe.describe(), EXIT_OK


def _check(_args):
    from . import describe
    out = describe.readiness()
    return out, EXIT_OK if out['ready'] else EXIT_INVALID


def _plan(args):
    from . import plan
    target = Path(args.output).resolve() if args.output else None
    if args.smoke:
        if not args.design or args.task or args.code_table:
            raise plan.PlanError('plan --smoke takes --design GEN, and neither --task nor --code-table')
        doc = plan.smoke(args.design)
    else:
        if not args.task or args.design:
            raise plan.PlanError('plan takes --task T (the standard plan of a frozen task), or --smoke --design GEN')
        doc = plan.standard(args.task, args.code_table, target.parent if target else None)
    if target is None:
        return doc, EXIT_OK
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, doc)
    return {'plan': str(target), 'id': doc['id'], 'groups': [g['id'] for g in doc['groups']]}, EXIT_OK


def _refused(call):
    """Run a step that starts no solver: what the entries refuse there is invalid input or a missing tool (exit code 2)."""
    from ..kernel.exttools import ToolMissing as Missing
    from . import execute, tb, tools
    try:
        return call()
    except (tools.ToolMissing, tools.ToolTooOld) as exc:
        raise Missing(str(exc)) from exc
    except tb.MeasureError as exc:
        raise execute.ExecuteError(str(exc)) from exc


def _listing(ex):
    return [{k: call[k] for k in ('group', 'view', 'test', 'fidelity', 'condition', 'codes')} for call in ex.calls]


def _run(args):
    from ..kernel import artifacts
    from ..kernel.toolstatus import Run
    from . import describe, execute, plan
    def start(**more):
        doc = plan.read(args.plan)
        view, bias = args.view, args.bias
        if args.post and doc['bias'] and not bias and view in (None, 'extracted'):
            view, bias = 'extracted', doc['bias']      # the values the design was qualified with: nothing to measure on it again
        return execute.Run(doc, args.design, args.out, post=args.post, views=VIEWS[view] if view else None, bias_file=bias,
                           timeout_s=args.timeout, parallel=args.parallel, **more)
    if args.dry_run:
        ex = _refused(start)
        return {'status': 'ready', 'calls': _listing(ex), 'warnings': ex.warnings()}, EXIT_OK

    def log(text):
        print(text, file=sys.stderr, flush=True)
    out = Path(args.out).resolve()
    with artifacts.Recorder(out) as made, Run(out, COMMAND, tool='measure', tool_version=describe.version()) as status:
        made.run = status
        ex = _refused(lambda: start(log=log, status=status))
        made.about = _about(ex)
        status.plan([(sid, label, 'sim', 'measure') for sid, label in ex.stages()])
        for text in ex.warnings():
            log('note: ' + text)
        status.update(message='%d point(s) in %d call(s)' % (sum(len(c['points']) for c in ex.calls), len(ex.calls)))
        try:
            summary = ex.run()
        finally:
            made.rows = _artifacts(ex, out)
            status.output(results=out / execute.RESULTS, bias=out / execute.BIAS if (out / execute.BIAS).is_file() else None,
                          artifacts=out / artifacts.NAME)
        failed = summary['points']['failed']
        code = EXIT_ERROR if failed else EXIT_OK
        if failed:
            # a crash, a time limit or a missing solver may pass the next time; a design that does not oscillate will not
            kinds = {row['failure_class'] for row in summary['failed']}
            status.update(last_failure={'kind': 'retryable' if kinds <= set(execute.tb.NOT_CACHED) else 'measurement',
                                        'error': '%d point(s) failed: %s' % (failed, ', '.join(sorted(map(str, kinds))))})
            status.finish('failed', error='%d of %d point(s) failed' % (failed, summary['points']['total']), exit_code=code)
    return dict(summary, status='failed' if failed else 'done', artifacts=str(out / artifacts.NAME)), code


def _stability(args):
    from . import stability
    try:
        codes = None if args.codes is None else [int(c) for c in args.codes.split(',')]
    except ValueError:
        return {'status': 'invalid', 'message': '--codes takes main codes, comma separated'}, EXIT_INVALID
    from .points import PointError
    from .postnet import PostError
    from .tb import MeasureError
    try:
        doc = stability.check(args.design, args.out, codes=codes, post=args.post, f_max=args.f_max_ghz * 1e9, timeout_s=args.timeout,
                              parallel=args.parallel, log=lambda text: print(text, file=sys.stderr, flush=True))
    except (stability.StabilityError, PointError, PostError, MeasureError) as exc:
        return {'status': 'invalid', 'message': str(exc)}, EXIT_INVALID
    return {'status': 'done' if doc['verdict'] != 'fail' else 'failed', 'verdict': doc['verdict'], 'view': doc['view'],
            'codes': [{'main': c['main'], 'verdict': c['verdict'], 'start_ghz': round(c['start']['f_hz'] / 1e9, 3) if c['start']['f_hz'] else None,
                       'high_modes': [{'f_ghz': round(m['f_hz'] / 1e9, 1), 'g_mS': round(m['g_S'] * 1e3, 2)} for m in c['high_modes']],
                       'reason': c['reason']} for c in doc['codes']],
            'result': str(Path(args.out).resolve() / 'stability.json')}, EXIT_OK if doc['verdict'] != 'fail' else EXIT_ERROR


def _about(ex):
    f = ex.facts
    return {'family': f['family'], 'variant': f['variant'], 'pdk': f['pdk'], 'design_id': f['design_id'], 'graph_hash': f['graph_hash']}


def _artifacts(ex, out):
    """The rows of artifacts.json: the table and the bias record, made from the design, the plan, the code table and the
    post-layout netlist."""
    from ..kernel import artifacts as A
    from . import bias, execute
    rows = []
    table, record = out / execute.RESULTS, out / execute.BIAS
    if not table.is_file():
        return rows
    sources = [A.design_source(ex.design), A.source('plan', ex.plan['path'])]
    if ex.plan['code_table']:
        sources.append(A.source('lut', ex.plan['code_table']))
    if ex.bias_file:
        sources.append(A.source('config', ex.bias_file))
    identity, facts = {'design_id': ex.facts['design_id']}, {}
    if record.is_file():
        rows.append(A.file_row(out, 'bias', 'config', record, made_from=sources, schema=bias.SCHEMA, stage='measure', identity=dict(identity)))
    if ex.package:
        sources.append(A.source('post_netlist', ex.package['folder'], digest=ex.package['content']))
        if ex.package['layout_id']:
            identity['layout_id'] = ex.package['layout_id']
        facts = {'parasitic_corner': ex.package['parasitic_corner']['name'], 'parameters_written': ex.package['parameters_written']}
    if rows:
        sources.append({'kind': 'config', 'id': 'bias', 'hash': rows[0]['hash']})
    rows.append(A.file_row(out, 'results', 'results', table, schema='ic.results.v1', stage='measure', identity=identity, made_from=sources,
                           facts=dict(facts, manifest=A.relative(execute.R.manifest_path(table), out), views=list(ex.views),
                                      points=ex.summary()['points'], plan=ex.plan['id'])))
    return rows


def _layout_context(args):
    from ..kernel import artifacts
    from ..kernel.toolstatus import Run
    from . import describe, layoutctx, layoutfile
    command = 'measure layout-context'
    target = Path(args.output).resolve()
    out = target.parent
    if target.name in ('status.json', artifacts.NAME) or target.is_dir():
        raise layoutctx.LayoutError('--output names a file of its own, not %s' % target.name)
    _own_folder(out, command)
    # everything is read and checked here: invalid input is refused before anything is written
    doc, made = layoutctx.build(args.elements, args.design, args.post, args.f_ghz)
    rows = []
    with Run(out, command, tool='measure', tool_version=describe.version()) as status:
        try:
            layoutfile.write(target, doc)
            rows = [_context_row(made, target)]
            status.output(layout_context=target, artifacts=out / artifacts.NAME)
        finally:
            _context_manifest(out, status.doc, rows, made)
    return {'status': 'done', 'output': str(target), 'elements': len(doc['elements']),
            'contacts': [t['net'] for t in doc['tank']['taps']], 'notes': doc['notes'],
            'artifacts': str(out / artifacts.NAME)}, EXIT_OK


def _own_folder(out, command):
    """One folder holds the records of one command: refuse to replace those of another."""
    from ..kernel.common import read_json
    for name in ('status.json', 'artifacts.json'):
        path = out / name
        if path.exists():
            try:
                other = read_json(path).get('command')
            except (OSError, ValueError, AttributeError):
                other = None
            if other != command:
                raise ValueError('%s belongs to another run (%s): give --output a folder of its own' % (path, other or 'unreadable'))


def _context_row(made, target):
    from ..kernel import artifacts as A
    from . import layoutfile
    package, facts = made['package'], made['facts']
    sources = [A.design_source(facts['design_dir']), A.source('post_netlist', package['folder'], digest=package['content']),
               A.source('passive_nport', Path(package['folder']) / made['nport']['file']), A.source('config', made['table'])]
    return A.file_row(target.parent, layoutfile.KIND, layoutfile.KIND, target, made_from=sources, schema=layoutfile.SCHEMA,
                      stage='measure', identity={'design_id': facts['design_id'],
                                                 'layout_id': package['layout_id'] or package['content']})


def _context_manifest(out, doc, rows, made):
    """artifacts.json of the command."""
    import datetime as dt
    from ..kernel import artifacts as A
    from ..kernel.receiptio import producer
    from ..kernel.vendored import artifacts as shared, fileio
    state = doc['state']
    if state == 'running':              # written before the block of the status ends
        error = sys.exc_info()[1]
        state = 'done' if error is None else 'cancelled' if isinstance(error, KeyboardInterrupt) else 'failed'
    who = producer()
    facts = made['facts']
    body = {'schema': shared.SCHEMA,
            'tool': dict(name=doc['tool'], version=doc['tool_version'], commit=who['commit'], dirty=who['dirty']),
            'command': doc['command'], 'run_id': doc['run_id'], 'created': dt.datetime.now().astimezone().isoformat(timespec='seconds'),
            'state': state, 'result': None,
            'design': A.design({k: facts[k] for k in ('family', 'variant', 'pdk', 'design_id', 'graph_hash')}), 'artifacts': rows}
    problems = shared.check(body)
    if problems:
        print('artifacts.json was not written: %s' % '; '.join(problems[:5]), file=sys.stderr)
    else:
        fileio.atomic_write_json(str(out / A.NAME), body)
