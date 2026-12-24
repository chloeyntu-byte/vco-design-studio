"""Moved to vco_studio/kernel/schematic_unit.py; this file keeps the old import path."""
import sys
from .kernel import schematic_unit

sys.modules[__name__] = schematic_unit
