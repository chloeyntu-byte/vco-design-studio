"""Run an optional external Python tool in a process of its own.

A tool action is one file, ``<output>/action.json`` (schema vco.tool-action.v1: the tool, the generated design with its
hashes, the options). ``python -m vco_studio.kernel.toolrun <output>/action.json`` runs it and writes ``<output>/result.json``;
the same line can be run by hand. The modules of an external tool are only imported in that process, never in the Studio.
A tool that answers several questions in a row (the optimizer) is a ``Session``: one JSON object per line in both ways.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from .common import ROOT, optional

SCHEMA_ACTION, SCHEMA_RESULT = 'vco.tool-action.v1', 'vco.tool-result.v1'
# tool -> (module, function(data, output, **options)) that runs in the process of the tool
ADAPTERS = {'caplab': ('measure.caplab_export', 'analyze'), 'isf': ('studio.isf', 'prepare')}
SESSIONS = {'optimizer': ('studio.optimizer_session', 'Session')}
LOG = 'tool.log'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def write(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def load(generated_dir):
    root = Path(generated_dir).resolve()
    data = {name: json.loads((root / (name + '.json')).read_text()) for name in ('project', 'graph', 'manifest')}
    if (root / 'binding.json').is_file():
        data['binding'] = json.loads((root / 'binding.json').read_text())
    if data['graph'].get('schema') != 'vco.graph.v1':
        raise ValueError('Expected a generated vco.graph.v1 design')
    from .common import electrical_hash
    from .identities import graph_hashes
    recorded = data['manifest'].get('graph_hash')
    binding = data.get('binding', data['project'].get('binding'))
    if recorded is not None and recorded not in graph_hashes(data['graph'], binding if isinstance(binding, dict) else None):
        raise ValueError('Generated graph does not match manifest identity')
    data['graph_hash'] = recorded or electrical_hash(data['graph'])
    data['generated_dir'] = str(root)
    data['input_files'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()
                           if p.is_file() and p.name in ('project.json', 'graph.json', 'manifest.json', 'binding.json', 'circuit.scs', 'registers.json')}
    for name, actual_hash in data['input_files'].items():
        expected_hash = data['manifest'].get('files', {}).get(name)
        if expected_hash is not None and expected_hash != actual_hash:
            raise ValueError('Generated input does not match manifest: ' + name)
    return data


def action_spec(tool, generated_dir, output_dir, **options):
    data = load(generated_dir)
    return {'schema': SCHEMA_ACTION, 'tool': tool, 'generated_dir': data['generated_dir'],
            'output_dir': str(Path(output_dir).resolve()), 'source_graph_hash': data['graph_hash'],
            'input_files': data['input_files'], 'options': options}


def check_input(spec):
    """The generated design of an action, refused when it changed after the action was written."""
    data = load(spec['generated_dir'])
    if data['graph_hash'] != spec['source_graph_hash'] or data['input_files'] != spec['input_files']:
        raise ValueError('Generated input changed after action preparation')
    return data


def _environment():
    path = [str(ROOT)] + [p for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p]
    return dict(os.environ, PYTHONPATH=os.pathsep.join(path))


def _stop(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            continue


def _tail(path, size=600):
    try:
        return Path(path).read_text(errors='replace')[-size:].strip()
    except OSError:
        return ''


def run(output, cancel_event=None):
    """Run ``<output>/action.json`` in its own process and return the result record of the tool."""
    output = Path(output)
    result = output / 'result.json'
    with (output / LOG).open('w', encoding='utf-8') as log:
        process = subprocess.Popen([sys.executable, '-m', 'vco_studio.kernel.toolrun', str(output / 'action.json')], cwd=str(output),
                                   env=_environment(), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        try:
            while True:
                try:
                    process.wait(0.2)
                    break
                except subprocess.TimeoutExpired:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError('Tool action cancelled')
        except BaseException:
            _stop(process)
            raise
    if not result.is_file():
        raise RuntimeError('The tool process ended with code %s and no result: %s' % (process.returncode, _tail(output / LOG)))
    answer = json.loads(result.read_text(encoding='utf-8'))
    if 'error' in answer:
        raise (ValueError if answer['error']['invalid'] else RuntimeError)(answer['error']['message'])
    return answer['result']


class Session:
    """A tool process that answers one request after another (methods of the class named in SESSIONS)."""

    def __init__(self, tool, log_file, **options):
        self.log_file = Path(log_file)
        self._log = self.log_file.open('w', encoding='utf-8')
        self.process = subprocess.Popen([sys.executable, '-m', 'vco_studio.kernel.toolrun', '--session', tool], env=_environment(),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, encoding='utf-8',
                                        start_new_session=True)
        try:
            self.info = self.call('open', **options)
        except BaseException:
            self.close()
            raise

    def call(self, method, **arguments):
        try:
            self.process.stdin.write(json.dumps({'method': method, 'arguments': arguments}, allow_nan=False) + '\n')
            self.process.stdin.flush()
            line = self.process.stdout.readline()
        except BrokenPipeError:
            line = ''
        if not line:
            raise RuntimeError('The tool process ended: ' + _tail(self.log_file))
        answer = json.loads(line)
        if 'error' in answer:
            raise (ValueError if answer['error']['invalid'] else RuntimeError)(answer['error']['message'])
        return answer['result']

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            _stop(self.process)
        self.process.stdout.close()
        self._log.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def action(spec, work, cancel_event=None, log=None):
    """Write the action file into its new output folder, call ``work(data, output)`` and record the receipt."""
    data = check_input(spec)
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError('Tool action cancelled')
    output = Path(spec['output_dir'])
    output.mkdir(parents=True, exist_ok=False)
    write(output / 'action.json', spec)
    receipt = {'schema': 'vco.tool-receipt.v1', 'tool': spec['tool'], 'source_graph_hash': data['graph_hash'],
               'input_identity': digest(spec), 'output_dir': str(output), 'qualified': False}
    try:
        if log:
            log('Running ' + spec['tool'] + ' on graph ' + data['graph_hash'][:12])
        result = dict(work(data, output))
        receipt.update(status=result.pop('status', 'completed'), **result)
    except Exception as exc:
        receipt.update(status='cancelled' if isinstance(exc, InterruptedError) else 'failed', error=str(exc),
                       error_type=type(exc).__name__)
        write(output / 'receipt.json', receipt)
        raise
    receipt['result_identity'] = digest(receipt)
    write(output / 'receipt.json', receipt)
    if log:
        log(receipt['status'].capitalize() + ' ' + spec['tool'] + ': ' + str(output / 'receipt.json'))
    return receipt


def _error(exc):
    return {'error': {'type': type(exc).__name__, 'message': str(exc) or repr(exc),
                      'invalid': isinstance(exc, (ValueError, KeyError, FileNotFoundError, FileExistsError))}}


def _adapter(table, tool):
    if tool not in table:
        raise ValueError('No action file of %r can be run by itself (possible: %s)' % (tool, ', '.join(sorted(table))))
    name, attribute = table[tool]
    module = optional(name)
    if module is None:
        raise ValueError('The part of Design Studio that runs %s is not installed (vco_studio/%s.py)' % (tool, name.replace('.', '/')))
    return getattr(module, attribute)


def _serve(tool, answers):
    target = None
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if request['method'] == 'open':
                target = _adapter(SESSIONS, tool)(**request['arguments'])
                result = target.info
            elif request['method'].startswith('_'):
                raise ValueError('Unknown method')
            else:
                result = getattr(target, request['method'])(**request['arguments'])
            text = json.dumps({'result': result}, allow_nan=False)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            text = json.dumps(_error(exc))
        answers.write(text + '\n')
        answers.flush()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--session']:
        answers = os.fdopen(os.dup(1), 'w', encoding='utf-8')
        os.dup2(2, 1)                 # what the tool prints goes to the log, not between the answers
        _serve(argv[1], answers)
        return 0
    if len(argv) != 1:
        raise SystemExit('usage: python -m vco_studio.kernel.toolrun ACTION.json')
    action = Path(argv[0]).resolve()
    spec = json.loads(action.read_text(encoding='utf-8'))
    output = action.parent
    try:
        if spec.get('schema') != SCHEMA_ACTION:
            raise ValueError('Not a %s file: %s' % (SCHEMA_ACTION, action))
        data = check_input(spec)
        answer = {'result': _adapter(ADAPTERS, spec['tool'])(data, output, **(spec.get('options') or {}))}
        write(output / 'result.json', dict({'schema': SCHEMA_RESULT, 'tool': spec['tool']}, **answer))
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        import traceback
        traceback.print_exc()
        write(output / 'result.json', dict({'schema': SCHEMA_RESULT, 'tool': spec.get('tool')}, **_error(exc)))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
