"""Moved to vco_studio/kernel/schematic_place.py; this file keeps the old import path."""
import sys
from .kernel import schematic_place

sys.modules[__name__] = schematic_place
