"""The advanced tools of the Studio: static port impedance, Cap Array Lab, the external circuit optimizer, ISF Explorer.

Every action needs a generated design and a new result folder and leaves a receipt. The external tools run in processes
of their own (toolrun.py); their modules are not imported here.
"""
from __future__ import annotations

import copy
import math
from pathlib import Path

from ..kernel import static_z, toolrun
from ..measure.caplab_export import caplab_analyze, export_caplab  # noqa: F401
from ..kernel.exttools import require, root
from ..kernel.toolrun import action_spec, write


def _check_cancel(event):
    if event is not None and event.is_set():
        raise InterruptedError('Integration cancelled at a candidate / analysis boundary')


def execute_action(spec, evaluate=None, cancel_event=None, log=None):
    options = dict(spec.get('options') or {})
    if spec['tool'] == 'optimizer' and not callable(evaluate):
        raise ValueError('external circuit optimizer requires an explicit project evaluator callback; no default synthetic objective')
    require(spec['tool'])

    def work(data, output):
        if spec['tool'] == 'optimizer':
            return _optimize(data, output, evaluate, cancel_event, log, **options)
        if spec['tool'] == 'z11':
            return _z11(data, output, **options)
        if spec['tool'] == 'caplab':
            return toolrun.run(output, cancel_event)
        raise ValueError('Unknown tool')
    return toolrun.action(spec, work, cancel_event, log)


def _z11(data, output, port, frequencies_hz, selected_instances=None):
    result, network = static_z.analyze(data, port, frequencies_hz, selected_instances)
    write(output / 'network.json', network)
    write(output / 'impedance.json', result['rows'])
    return dict(result, network=str(output / 'network.json'))


def _optimize(data, output, evaluate, cancel_event, log, variables, budget=12, batch_size=4,
              algorithm='bayesian_optimization', seed=1, parameters=None):
    if not 1 <= int(budget) <= 100000 or not 1 <= int(batch_size) <= int(budget):
        raise ValueError('Invalid optimization budget/batch size')
    names = [v['parameter_id'] for v in variables]
    if len(names) != len(set(names)) or not set(names).issubset(data['graph'].get('parameters', {})):
        raise ValueError('Variables must uniquely name existing shared graph parameters')

    with toolrun.Session('optimizer', output / toolrun.LOG, variables=variables, algorithm=algorithm, seed=seed,
                         parameters=parameters) as optimizer:
        history = _search(optimizer, data, output, evaluate, cancel_event, log, int(budget), int(batch_size))
    return dict(_summary(history, output, algorithm, seed), **optimizer.info)


def _search(optimizer, data, output, evaluate, cancel_event, log, budget, batch_size):
    from ..kernel.generator import generate
    history = []
    while len(history) < budget:
        _check_cancel(cancel_event)
        candidates = optimizer.call('ask', count=min(batch_size, budget - len(history)))
        evaluated = []
        for values in candidates:
            _check_cancel(cancel_event)
            index = len(history)
            candidate_dir = output / ('candidate-%04d' % index)
            project = copy.deepcopy(data['project'])
            project.setdefault('parameters', {}).update(values)
            manifest = generate(project, candidate_dir)
            observation = evaluate(project, candidate_dir)
            write(candidate_dir / 'evaluator-observation.json', observation)
            missing = {'status', 'feasible', 'total_violation'} - set(observation)
            if missing:
                raise ValueError('Evaluator must explicitly provide status, feasible and total_violation; missing ' + ', '.join(sorted(missing)))
            status = observation['status']
            if status == 'cancelled':
                raise InterruptedError('Candidate evaluator reported cancellation')
            if status not in ('completed', 'failed', 'not_evaluated'):
                raise ValueError('Evaluator status must be completed, failed, not_evaluated or cancelled')
            feasible = observation['feasible']
            violation = float(observation['total_violation'])
            if type(feasible) is not bool or not math.isfinite(violation) or violation < 0:
                raise ValueError('Evaluator feasible must be bool and total_violation must be finite and nonnegative')
            if status == 'completed' and feasible != (violation == 0):
                raise ValueError('Completed evaluator feasible disagrees with total_violation')
            if status != 'completed' and feasible:
                raise ValueError('Failed or unevaluated candidates cannot be feasible')
            merit, objectives = None, []
            if status == 'completed':
                merit = float(observation['merit'])
                objectives = observation.get('objectives', [merit])
                objectives = [{'score': float(item['score'] if isinstance(item, dict) else item)} for item in objectives]
                if not all(math.isfinite(v) for v in [merit] + [item['score'] for item in objectives]) or not objectives:
                    raise ValueError('Completed evaluator returned invalid objectives')
            evaluation_class = ('feasible' if feasible else 'constraint_failure') if status == 'completed' else ('evaluation_failure' if status == 'failed' else 'not_evaluated')
            row = {'candidate_id': 'candidate-%04d' % index, 'values': values, 'status': status,
                   'evaluation_class': evaluation_class,
                   'metrics': {'merit': merit, 'objectives': objectives, 'total_violation': violation, 'feasible': feasible},
                   'violations': observation.get('violations', []),
                   'evidence': observation.get('evidence', {}), 'manifest': manifest, 'directory': str(candidate_dir)}
            write(candidate_dir / 'optimizer-evaluation.json', row)
            history.append(row)
            if status == 'completed':
                evaluated.append(row)
            write(output / 'history.json', history)
            if log:
                log(row['candidate_id'] + ' ' + evaluation_class + ' merit=' + str(merit))
        optimizer.call('tell', rows=evaluated)
    return history


def _summary(history, output, algorithm, seed):
    completed = [row for row in history if row['status'] == 'completed']
    feasible_rows = [row for row in completed if row['metrics']['feasible']]
    rank = lambda row: (row['metrics']['total_violation'], row['metrics']['merit'])
    best = min(feasible_rows, key=rank) if feasible_rows else None
    best_unqualified = min(completed, key=rank) if completed and not feasible_rows else None
    outcome = 'feasible_candidates_available' if feasible_rows else 'all_completed_candidates_infeasible' if completed else 'no_completed_evaluations'
    return {'status': 'completed' if completed else 'failed', 'outcome': outcome,
            'algorithm': algorithm, 'seed': seed, 'evaluations': len(history), 'best': best, 'best_unqualified': best_unqualified,
            'completed_evaluations': len(completed), 'feasible_evaluations': len(feasible_rows),
            'failed_evaluations': sum(row['status'] == 'failed' for row in history),
            'not_evaluated_count': sum(row['status'] == 'not_evaluated' for row in history),
            'history': str(output / 'history.json'), 'qualification': 'evaluator_dependent_exploration',
            'limitations': ['external circuit optimizer chooses candidates; evaluator evidence controls electrical validity.',
                            'Optimization success does not qualify phase noise, startup, PVT coverage or final code maps.']}


def optimize(generated_dir, variables, evaluate, output_dir, **options):
    cancel_event, log = options.pop('cancel_event', None), options.pop('log', None)
    return execute_action(action_spec('optimizer', generated_dir, output_dir, variables=variables, **options),
                          evaluate=evaluate, cancel_event=cancel_event, log=log)


def z11_analyze(generated_dir, output_dir, port, frequencies_hz, **options):
    return execute_action(action_spec('z11', generated_dir, output_dir, port=list(port), frequencies_hz=list(frequencies_hz),
                                      **options))


def require_isf(level):
    """Refuse a testbench level whose tools are missing: ISF Explorer itself is only needed for L-d."""
    for tool in ('tbgen', 'isf') if level == 'L-d' else ('tbgen',):
        root(tool)


def prepare_isf(generated, output, *, open_ui=False, gm=None, native_binding=None, completeness='L-d', cancel_event=None):
    """Export a private DUT and build the requested VCO testbench level (isf.prepare, in its own process)."""
    if completeness not in ('L-a', 'L-b', 'L-c', 'L-d'):
        raise ValueError('Unknown testbench completeness level: ' + str(completeness))
    if open_ui and completeness != 'L-d':
        raise ValueError('Opening ISF Explorer requires L-d')
    require_isf(completeness)
    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise FileExistsError('ISF output must be new or empty')
    output.mkdir(parents=True, exist_ok=True)
    write(output / 'action.json', action_spec('isf', generated, output, open_ui=open_ui, gm=gm, native_binding=native_binding,
                                              completeness=completeness))
    return toolrun.run(output, cancel_event)
