"""Commands registered by the other modules of the package (module, commands), and which part is missing when a command's
module is not installed.

A module with ``cli_register(sub)`` and ``cli_dispatch(args)`` is listed here. Design Studio also runs without the
automatic design and the delivery parts (data/ownership.json); their commands then answer with exit code 2 and the
name of the missing part.
"""
MODULES = (
    ('autodesign.knowledge', ('kb', 'diagnose-result')),
    ('autodesign.select', ('select', 'seed', 'table')),
    ('autodesign.autosize', ('autosize', 'campaign', 'ratio-design', 'campaign-worker')),
    ('studio.tools_cli', ('z11', 'caplab-export', 'tool-run')),
    ('measure.loopgain', ('loopgain', 'tank-scan')),
    ('autodesign.sizing', ('plan',)),
    ('measure.cmtest', ('cm-test',)),
    ('delivery.calibration', ('flow-calibrate',)),
    ('measure.cmr_z11', ('cmr-design',)),
    ('measure.command', ('measure',)),
    ('autodesign.flows', ('recipe',)),
    ('delivery.stages', ('verify', 'handoff', 'deliver')),
    ('kernel.schematic', ('schematic',)),
    ('kernel.topology_view', ('topology',)),
    ('studio.isf', ('isf',)),
    ('studio.tb_launch', ('tb',)),
    ('autodesign.steps', ('step', 'run')),
    ('studio.handoff', ('to-layout',)),
    ('kernel.packs', ('pack',)),
    ('kernel.pdkreg', ('pdk',)),
    ('kernel.passive_select', ('passive',)),
    ('kernel.worklib', ('worklib',)),
    ('kernel.mco_profile', ('mco-variables',)),
)
# commands declared in cli.py whose work is done by an optional module
CORE = (
    ('delivery.postcal', ('postcal',)),
    ('delivery.representative', ('representative',)),
    ('autodesign.evidence', ('evidence-query', 'evidence-point')),
    ('delivery.flow', ('flow-init', 'flow-status', 'flow-next', 'flow-add', 'flow-mark', 'flow-measure', 'flow-sweep',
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
    """What ``command`` needs and is not installed (its module, or the layer that module is built on), else None."""
    from .common import find
    name = next((name for name, commands in MODULES + CORE if command in commands), None)
    return find(name)[1] if name else None


def owned(layer):
    """The commands whose work is done by a module of ``layer`` (a layer with a folder, e.g. autodesign), in the order of
    the tables above. Read from the tables only: it works when the layer is not installed."""
    return tuple(command for name, commands in MODULES + CORE if name.startswith(layer + '.') for command in commands)


def part(module):
    """The layer of data/ownership.json a module belongs to (kernel, measurement, studio, autodesign, delivery)."""
    from .common import ROOT, read_json
    try:
        layers = read_json(ROOT / 'data' / 'ownership.json')['layers']
    except (OSError, ValueError, KeyError):
        return None
    return next((name for name, row in layers.items()
                 if module in row['modules'] or module.split('.')[0] == row.get('folder', '')), None)
