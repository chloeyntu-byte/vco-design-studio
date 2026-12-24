"""The external circuit optimizer behind ask / tell; runs in the process of the tool (toolrun.Session).

Site key ``tools.optimizer``: the folder, or ``{"root": folder, "package": name}`` when its Python package is not called
``circuit_optimizer``.
"""
from ..kernel import site
from ..kernel.exttools import module, source

ALGORITHMS = ('random', 'differential_evolution', 'nsga2', 'bayesian_optimization')


class Session:
    def __init__(self, variables, algorithm, seed=1, parameters=None):
        entry = site.load()['tools'].get('optimizer')
        package = (entry.get('package') if isinstance(entry, dict) else None) or 'circuit_optimizer'
        engine = module('optimizer', package + '.optimizers')
        if algorithm not in getattr(engine, 'ALGORITHMS', ALGORITHMS):
            raise ValueError('Unsupported external circuit optimizer algorithm')
        self.engine = engine.PopulationGenerator(variables, algorithm=algorithm, seed=seed, parameters=parameters)
        self.info = {'engine': package + '.optimizers.PopulationGenerator',
                     'sources': [source(engine)] + [source(module('optimizer', package + '.' + name))
                                                   for name in ('metrics', 'engineering')],
                     'engine_version': getattr(module('optimizer', package), '__version__', None)}

    def ask(self, count):
        return self.engine.ask(count)

    def tell(self, rows):
        self.engine.tell(rows)
