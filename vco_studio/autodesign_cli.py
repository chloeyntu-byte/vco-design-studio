"""The command line of the automatic design: ``./autodesign`` (or ``python -m vco_studio.autodesign``).

It offers the commands the automatic design does (cli_ext.owned('autodesign')), ``describe --json`` and ``--version``.
A command runs through the same code as ``launch <command>``, which stays: same output and exit code. So the usage line
of a command's ``--help`` still starts with ``launch``. ``pack`` is the pack command of ``launch`` as well (install,
remove, verify, export work on the packs of kind ``autodesign``); ``pack list`` shows those packs in full, where
``launch pack list`` lists them as another tool's.
"""
from __future__ import annotations

import json
import sys

from . import cli
from .kernel import cli_ext
from .kernel.cliutil import EXIT_INVALID, EXIT_OK, InvalidRequest
from .kernel.common import optional

PROG = 'autodesign'


def _missing(what):
    return cli._error('missing_dependency', ModuleNotFoundError(
        '%s %s needs the automatic design (vco_studio/autodesign), which is not installed' % (PROG, what)), EXIT_INVALID)


def _help(about):
    lines = ['usage: %s [--command-wrapper PREFIX] <command> [options]' % PROG, '',
             'VCO Automatic Design %s: design a VCO step by step (flow table, strategies, lookup, knowledge).' % about.version(),
             'Each command takes --help; `launch <command>` is the same command.', '', 'commands:']
    purposes = {}
    for row in about.COMMANDS.values():
        word = row['usage'].split()[1]
        if not row.get('internal'):
            purposes.setdefault(word, row.get('group') or row['purpose'])
    lines += ['  %-16s %s' % (word, text) for word, text in purposes.items()]
    lines += ['  %-16s %s' % ('ui', 'the window (needs an X display): new task, run, results, delivery')]
    lines += ['  %-16s %s' % ('pack', 'automatic-design packs (<family>.autodesign): list / info / verify / install / remove / export')]
    lines += ['  %-16s %s' % ('describe', 'the tool self-description (--json)'), '  %-16s %s' % ('--version', 'the version')]
    return '\n'.join(lines)


def main(argv=None):
    if sys.version_info < (3, 11):
        print(json.dumps({'status': 'error', 'message': 'Python 3.11+ required; set VCO_STUDIO_PYTHON'}), file=sys.stderr)
        return EXIT_INVALID
    try:
        argv = cli.take_command_wrapper(list(sys.argv[1:] if argv is None else argv))
    except InvalidRequest as exc:
        return cli._error('invalid_request', exc, EXIT_INVALID)
    command = argv[0] if argv else None
    if command in cli_ext.owned('autodesign'):
        return cli.main(argv)
    if command == 'pack':
        recipes = optional('autodesign.recipes')
        if recipes is None:
            return _missing(command)
        if argv[1:2] == ['list'] and set(argv[2:]) <= {'--json'}:
            out = recipes.listing()
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return EXIT_OK if out['status'] == 'ok' else 1
        return cli.main(argv)
    if command == 'ui':
        ui = optional('autodesign.ui')
        if ui is None:
            return _missing(command)
        try:
            ui.main(argv[1:])
        except ui.Unavailable as exc:
            return cli._error('missing_dependency', exc, EXIT_INVALID)
        return EXIT_OK
    if command in ('-h', '--help', '--version', 'describe'):
        about = optional('autodesign.describe')
        if about is None:
            return _missing(command)
        if command == '--version':
            print(about.version())
        elif command != 'describe':
            print(_help(about))
        elif set(argv[1:]) <= {'--json'}:
            print(json.dumps(about.describe(), ensure_ascii=False, indent=2))
        else:
            print(_help(about) if set(argv[1:]) & {'-h', '--help'} else 'usage: %s describe --json' % PROG)
            return EXIT_OK if set(argv[1:]) & {'-h', '--help'} else EXIT_INVALID
        return EXIT_OK
    message = ('no command given (%s --help)' % PROG if command is None else
               '%r is not a command of the automatic design (%s --help; the other commands are under launch)' % (command, PROG))
    return cli._error('invalid_request', ValueError(message), EXIT_INVALID)


if __name__ == '__main__':
    raise SystemExit(main())
