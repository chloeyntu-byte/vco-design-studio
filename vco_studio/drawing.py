"""Moved to vco_studio/kernel/drawing.py; this file keeps the old import path."""
import sys
from .kernel import drawing

sys.modules[__name__] = drawing
