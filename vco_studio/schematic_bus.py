"""Moved to vco_studio/kernel/schematic_bus.py; this file keeps the old import path."""
import sys
from .kernel import schematic_bus

sys.modules[__name__] = schematic_bus
