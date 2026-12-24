"""Moved to vco_studio/kernel/pdkreg.py; this file keeps the old import path."""
import sys
from .kernel import pdkreg

sys.modules[__name__] = pdkreg
