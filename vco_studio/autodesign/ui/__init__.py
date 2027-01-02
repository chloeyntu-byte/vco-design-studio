"""The window of the automatic design: ``./autodesign ui`` (docs/AUTODESIGN_UI.md).

The window starts commands (``./autodesign ...``, ``./launch flow-init|gui|deliver``) and reads the files they write;
it runs no design code itself, and no design module imports it. Files: commands.py (the argument lists), model.py (what
the files of a task say), jobs.py (the processes it starts), app.py (the window).
"""
from __future__ import annotations

import argparse
import os

PAGES = ('task', 'run', 'results', 'deliver', 'files')


class Unavailable(RuntimeError):
    """The window cannot open here: no display, or a Python without Tk."""


def parser():
    p = argparse.ArgumentParser(prog='autodesign ui', description='the window of the automatic design (needs an X display)')
    p.add_argument('--task', '--run-dir', dest='task', metavar='DIR',
                   help='open this task directory (or the output directory of autosize, or a file of the task such as freeze.json); nothing is started')
    p.add_argument('--page', choices=PAGES, help='page to show first')
    return p


def main(argv):
    args = parser().parse_args(argv)
    if not os.environ.get('DISPLAY'):
        raise Unavailable('the window needs an X display and DISPLAY is not set: open it from a desktop or VNC session, or '
                          'use the commands (autodesign --help)')
    try:
        import tkinter as tk
    except ImportError as exc:
        raise Unavailable('this Python has no Tk (%s)' % exc) from exc
    try:
        root = tk.Tk(className='VcoAutodesign')
    except tk.TclError as exc:
        raise Unavailable('cannot open the display %s: %s' % (os.environ['DISPLAY'], exc)) from exc
    from .app import App
    App(root, task=args.task, page=args.page)
    root.mainloop()
