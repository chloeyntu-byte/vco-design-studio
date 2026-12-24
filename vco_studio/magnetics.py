"""Moved to vco_studio/kernel/magnetics.py; this file keeps the old import path."""
import sys
from .kernel import magnetics

sys.modules[__name__] = magnetics
