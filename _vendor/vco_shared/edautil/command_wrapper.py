"""Command-wrapper hook (tool contract v1.5): the caller injects a lock / queue prefix for the external EDA commands a
tool starts (Virtuoso, Calibre, EMX, Spectre); the tool itself knows no lock service.

The wrapper is an argv prefix, given as ``--command-wrapper "<prefix>"`` or the environment variable
``VCO_COMMAND_WRAPPER``: a shell-quoted string or a JSON list. Placeholders, replaced in every element:
  {resource}  the kind of command: 'virtuoso', 'calibre', 'emx', 'spectre', ... (the tool documents its own list)
  {library}   the OA library an OA step works on ('' otherwise)
Example: VCO_COMMAND_WRAPPER='my-lock run eda:{resource} --wait 7200 --'
The option wins over the environment; '' or [] disables wrapping. Same convention as rc-annot ``rcannot.wrapper``.
"""
import json
import os
import shlex

ENV = 'VCO_COMMAND_WRAPPER'
OPTION = '--command-wrapper'
PLACEHOLDERS = ('{resource}', '{library}')
_configured = None            # set from the CLI; overrides the environment


def configure(spec):
    """Set the wrapper for this process ('' or [] disables it, None falls back to the environment)."""
    global _configured
    _configured = spec


def current_spec(environ=None):
    if _configured is not None:
        return _configured
    return (os.environ if environ is None else environ).get(ENV)


def parse(spec):
    """argv prefix list of a spec (None / '' / [] -> [])."""
    if spec is None or spec == '' or spec == []:
        return []
    if isinstance(spec, (list, tuple)):
        return [str(x) for x in spec]
    s = str(spec).strip()
    if s.startswith('['):
        value = json.loads(s)
        if not isinstance(value, list):
            raise ValueError('%s JSON form must be a list' % ENV)
        return [str(x) for x in value]
    return shlex.split(s)


def prefix(resource, library=None, spec=None):
    """The configured prefix with placeholders filled (``spec`` overrides the configured / environment one)."""
    words = parse(current_spec() if spec is None else spec)
    return [x.replace('{resource}', resource or '').replace('{library}', library or '') for x in words]


def wrap(cmd, resource, library=None, spec=None):
    """``cmd`` (argv list) behind the prefix; unchanged without a wrapper."""
    return prefix(resource, library, spec) + list(cmd)


def add_argument(parser, help_resources=''):
    """Add ``--command-wrapper`` to an argparse parser (call :func:`configure` with the parsed value)."""
    parser.add_argument(OPTION, dest='command_wrapper', default=None,
                        help='argv prefix for every external EDA command (also %s); placeholders {resource}%s and '
                             '{library}' % (ENV, (' (%s)' % help_resources) if help_resources else ''))
    return parser


def describe(resources=None):
    """Self-description block for ``describe --json``."""
    return {'env': ENV, 'option': OPTION, 'placeholders': list(PLACEHOLDERS), 'resources': dict(resources or {}),
            'active': parse(current_spec())}
