"""Moved to vco_studio/kernel/split_schematic.py; this file keeps the old import path."""
import sys
from .kernel import split_schematic

sys.modules[__name__] = split_schematic
