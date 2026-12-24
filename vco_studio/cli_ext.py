"""Commands registered by the other modules of the package (module, commands), and which part is missing when a command's
module is not installed.

A module with ``cli_register(sub)`` and ``cli_dispatch(args)`` is listed here. Design Studio also runs without the
automatic design and the delivery parts (data/ownership.json); their commands then answer with exit code 2 and the
name of the missing part.
"""
MODULES = (
    ('knowledge', ('kb', 'diagnose-result')),
    ('select', ('select', 'seed', 'table')),
    ('autosize', ('autosize', 'campaign', 'ratio-design', 'campaign-worker')),
    ('tools_cli', ('z11', 'caplab-export', 'tool-run')),
    ('loopgain', ('loopgain', 'tank-scan')),
    ('sizing', ('plan',)),
    ('cmtest', ('cm-test',)),
    ('calibration', ('flow-calibrate',)),
    ('cmr_z11', ('cmr-design',)),
    ('flows', ('recipe',)),
    ('stages', ('verify', 'handoff', 'deliver')),
    ('schematic', ('schematic',)),
    ('topology_view', ('topology',)),
    ('isf', ('isf',)),
    ('tb_launch', ('tb',)),
    ('steps', ('step', 'run')),
    ('handoff', ('to-layout',)),
    ('packs', ('pack',)),
    ('pdkreg', ('pdk',)),
    ('passive_select', ('passive',)),
    ('worklib', ('worklib',)),
    ('mco_profile', ('mco-variables',)),
)
# commands declared in cli.py whose work is done by an optional module
CORE = (
    ('postcal', ('postcal',)),
    ('representative', ('representative',)),
    ('evidence', ('evidence-query', 'evidence-point')),
    ('flow', ('flow-init', 'flow-status', 'flow-next', 'flow-add', 'flow-mark', 'flow-measure', 'flow-sweep',
              'flow-converge', 'flow-freeze')),
)


def register(sub):
    for _, module in _modules():
        module.cli_register(sub)


def dispatch(args):
    for _, module in _modules():
        out = module.cli_dispatch(args)
        if out is not None:
            return out
    raise ValueError('unknown command ' + str(args.command))


def _modules():
    from .common import optional
    found = ((name, optional(name)) for name, _ in MODULES)
    return [(name, module) for name, module in found if module is not None]


def missing(command):
    """The module ``command`` needs when it is not installed, else None."""
    from .common import optional
    name = next((name for name, commands in MODULES + CORE if command in commands), None)
    return name if name and optional(name) is None else None


def part(module):
    """The layer of data/ownership.json a module belongs to (kernel, measurement, studio, autodesign, delivery)."""
    from .common import ROOT, read_json
    try:
        layers = read_json(ROOT / 'data' / 'ownership.json')['layers']
    except (OSError, ValueError, KeyError):
        return None
    return next((name for name, row in layers.items()
                 if module in row['modules'] or module.split('.')[0] == row.get('folder', '')), None)
