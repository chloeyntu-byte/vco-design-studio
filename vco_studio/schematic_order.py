"""Moved to vco_studio/kernel/schematic_order.py; this file keeps the old import path."""
import sys
from .kernel import schematic_order

sys.modules[__name__] = schematic_order
