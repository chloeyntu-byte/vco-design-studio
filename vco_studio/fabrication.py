"""Moved to vco_studio/kernel/fabrication.py; this file keeps the old import path."""
import sys
from .kernel import fabrication

sys.modules[__name__] = fabrication
