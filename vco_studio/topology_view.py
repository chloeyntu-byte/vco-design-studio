"""Moved to vco_studio/kernel/topology_view.py; this file keeps the old import path."""
import sys
from .kernel import topology_view

sys.modules[__name__] = topology_view
if __name__ == '__main__':
    raise SystemExit(topology_view.main())
