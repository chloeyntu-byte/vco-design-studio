"""The processes the window starts. A run is a session of its own: it goes on when the window closes, and its status file
says how it is doing to whoever opens the task next (also when a command line started it)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from ...kernel import site


def environment():
    """The environment of the commands: that of the window, the Python of the window, and the values of the site key
    ``ui_environment`` that are not set (a window opened from a desktop has none of the variables a shell or an agent sets,
    for example the holder name the site's lock command asks for)."""
    env = dict(os.environ)
    env.setdefault('VCO_STUDIO_PYTHON', sys.executable)
    for k, v in (site.load().get('ui_environment') or {}).items():
        env.setdefault(k, str(v))
    return env


def query(argv, timeout=180):
    """The JSON document a short command prints; RuntimeError with the message of the command when it fails."""
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                       env=environment(), encoding='utf-8', errors='replace')
    try:
        doc = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        doc = {}
    if p.returncode:
        raise RuntimeError(message(p.stderr) or doc.get('message') or 'exit code %d' % p.returncode)
    return doc


def message(text):
    """The error message of a command's stderr: its JSON error line, else its last line."""
    lines = [x for x in (text or '').splitlines() if x.strip()]
    for line in reversed(lines):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get('message'):
            return str(doc['message'])
    return lines[-1].strip() if lines else ''


class Job:
    """One started command: ``<name>.log`` has its command line and stderr, ``<name>.json`` its stdout."""

    def __init__(self, argv, folder, name):
        self.argv, self.name = [str(x) for x in argv], '%s-%s' % (time.strftime('%Y%m%d-%H%M%S'), name)
        folder.mkdir(parents=True, exist_ok=True)
        self.log, self.out = folder / (self.name + '.log'), folder / (self.name + '.json')
        with open(self.log, 'a', encoding='utf-8') as err, open(self.out, 'wb') as out:
            err.write('$ ' + ' '.join(self.argv) + '\n')
            err.flush()
            self.p = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
                                      env=environment())

    def poll(self):
        return self.p.poll()

    def error(self):
        try:
            return message(''.join(self.log.read_text(encoding='utf-8', errors='replace').splitlines(True)[1:]))
        except OSError:
            return ''


def request_cancel(status):
    """Ask a run to stop: the cancel file its status names (tool contract, section 2)."""
    from pathlib import Path
    p = Path((status.doc.get('cancel') or {}).get('file') or status.path.parent / 'control' / 'cancel')
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(time.strftime('%Y-%m-%dT%H:%M:%S') + ' autodesign ui\n', encoding='utf-8')
    return p


def remind(status):
    """The other way to cancel (SIGTERM), for a run that answers the cancel file but goes on: to the process alone, its
    group can hold the shell of a run that a command line started."""
    os.kill(int(status.doc['pid']), signal.SIGTERM)


def clear_cancel(folders):
    """Remove the cancel file an earlier run left: a new run in the same directory would stop at its first look at it."""
    for d in folders:
        p = d / 'control' / 'cancel'
        if p.is_file():
            p.unlink()
