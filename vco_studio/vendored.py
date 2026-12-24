"""Moved to vco_studio/kernel/vendored.py; this file keeps the old import path."""
import sys
from .kernel import vendored

sys.modules[__name__] = vendored
