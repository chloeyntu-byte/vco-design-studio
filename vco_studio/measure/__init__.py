"""Measure layer: the two entries every simulation of the design flow goes through, and the result long table.

    from vco_studio.measure import results, tb, scan
    out = tb.run_tests(design_dir, 'OSC_PN', points, out_dir=...)       # named tests of the VCO TB Generator
    out = scan.scan(design_dir, codes, out_dir=...)                     # small-signal scan of Tank Scan Lab
    results.append(table_csv, out['rows'])                              # ic.results.v1

The layer sits below Design Studio and the automatic design and above the kernel: it imports kernel modules, the
standard library and the two executing tools found through the site profile (``tools.tbgen``, ``tools.caplab``).
The entries load on first use, so importing the package needs neither tool.
"""
from . import points, results

__all__ = ['points', 'results', 'run_tests', 'scan', 'tb', 'tools']


def __getattr__(name):
    if name in ('tb', 'scan', 'tools'):
        from importlib import import_module
        return import_module('.' + name, __name__)
    if name == 'run_tests':
        from .tb import run_tests
        return run_tests
    raise AttributeError(name)
