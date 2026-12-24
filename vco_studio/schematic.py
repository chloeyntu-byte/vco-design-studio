"""Moved to vco_studio/kernel/schematic.py; this file keeps the old import path."""
import sys
from .kernel import schematic

sys.modules[__name__] = schematic
if __name__ == '__main__':
    raise SystemExit(schematic.main())
