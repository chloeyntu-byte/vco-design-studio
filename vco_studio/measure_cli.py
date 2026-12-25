"""The command line of the measure layer: ``./measure`` (or ``python -m vco_studio.measure``).

``run``, ``plan``, ``check`` and ``describe`` run through the same code as ``launch measure <command>`` (measure/command.py), with the
same output and exit code; ``--version`` is the version of this tool."""
from __future__ import annotations

import sys

from . import cli
from .kernel.common import optional

PROG = 'measure'


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ['--version']:
        about = optional('measure.describe')
        if about is not None:
            print(about.version())
            return cli.EXIT_OK
    head = []
    while argv[:1] and argv[0].startswith('--command-wrapper'):        # the prefix option may stand before the command
        n = 1 if '=' in argv[0] else 2
        head, argv = head + argv[:n], argv[n:]
    return cli.main(head + [PROG] + argv)


if __name__ == '__main__':
    raise SystemExit(main())
