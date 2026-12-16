"""One bounded subprocess runner for every solver launch (Spectre HB/PN, AC, ...).

Guarantees:
  * the child runs in its own session/process group;
  * timeout, cancellation and *any* interruption of the caller (Ctrl-C, SIGTERM
    turned into an exception, unexpected error) terminate the whole group
    (SIGTERM, then SIGKILL) -- no orphaned Spectre keeps a CPU or disk busy;
  * elapsed time uses a monotonic clock;
  * the stop reason is explicit: None | 'timeout' | 'cancelled' | 'interrupted'.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path


class SolverInterrupted(RuntimeError):
    pass


_GATE = None


def set_parallel(n):
    """Cap the solver children this process runs at once (every thread; parallel launches of autosize.Executor and
    cmtest). n <= 1 or None: no cap (the default; callers are sequential). The site sim_lock_command still decides
    when each child starts; this only bounds how many of this process's children wait for or hold a slot."""
    global _GATE
    _GATE = threading.BoundedSemaphore(int(n)) if n and int(n) > 1 else None


def _gate_enter(cancel_event):
    gate = _GATE
    if gate is None:
        return None
    while not gate.acquire(timeout=0.5):
        if cancel_event is not None and cancel_event.is_set():
            raise SolverInterrupted('cancelled while waiting for a parallel solver slot')
    return gate


def wrap_env(argv, env_script, label='vco-env'):
    """Source an environment script (if given) in a bash child, then exec argv."""
    if env_script and Path(env_script).is_file():
        return ['/bin/bash', '-c', 'source "$1" >/dev/null; shift; exec "$@"', label, str(env_script)] + [str(a) for a in argv]
    return [str(a) for a in argv]


def _kill_group(proc, grace=3.0):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass


def run_bounded(command, cwd, timeout_s, stdout_path, cancel_event=None, on_start=None, poll_s=0.2, solver_kind=None, env=None):
    """Run ``command`` in ``cwd``; returns a dict receipt fragment.

    ``on_start(pid)`` is called right after launch (e.g. to persist a receipt). ``env``: the child environment (a
    worker thread passes the solver ledger explicitly, solver_budget.child_env); default the process environment.
    Raises SolverInterrupted after cleaning up if the caller is interrupted.
    """
    if timeout_s is None or not (float(timeout_s) > 0):
        raise ValueError('timeout_s must be a positive number of seconds')
    timeout_s = float(timeout_s)
    t0 = time.monotonic()
    wall0 = time.time()
    stop = None
    from .solver_budget import current
    from .common import write_json
    receipt_path = Path(cwd) / 'solver-process.json'
    if solver_kind and receipt_path.exists():
        raise FileExistsError('solver receipt already exists: ' + str(receipt_path))
    budget = current() if solver_kind else None
    receipt = budget.reserve(solver_kind, cwd, command) if budget else (
        dict(schema='vco.solver.process.v1', kind=solver_kind, cwd=str(Path(cwd).resolve()),
             argv=[str(c) for c in command], state='reserved') if solver_kind else None)
    if receipt is not None:
        write_json(receipt_path, receipt)  # durable reservation BEFORE creating a process
    proc = None
    gate = None
    try:
        gate = _gate_enter(cancel_event)
        if gate is not None:
            t0, wall0 = time.monotonic(), time.time()      # the timeout and elapsed time start with the child
        with open(stdout_path, 'w') as out:
            proc = subprocess.Popen(command, cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=env)
            try:
                if on_start:
                    on_start(proc.pid)
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        stop = 'cancelled'
                        _kill_group(proc)
                        break
                    if time.monotonic() - t0 > timeout_s:
                        stop = 'timeout'
                        _kill_group(proc)
                        break
                    time.sleep(poll_s)
            except BaseException as exc:  # KeyboardInterrupt, SystemExit, errors in on_start
                _kill_group(proc)
                raise SolverInterrupted('interrupted: %s' % type(exc).__name__) from exc
    except BaseException as exc:
        if receipt is not None:
            receipt.update(state='failed', stop_reason='interrupted' if proc else 'launch_failed', error=str(exc))
        raise
    finally:
        if gate is not None:
            gate.release()
        if receipt is not None:
            receipt.update(pid=proc.pid if proc else None, exit_code=proc.returncode if proc else None,
                           start_epoch=wall0, elapsed_s=time.monotonic()-t0)
            if receipt['state'] == 'reserved': receipt.update(state='finished', stop_reason=stop)
            write_json(receipt_path, receipt)
            if budget: budget.settle(receipt)
    return {
        'pid': proc.pid,
        'exit_code': proc.returncode,
        'stop_reason': stop,
        'start_epoch': wall0,
        'elapsed_s': time.monotonic() - t0,
    }
