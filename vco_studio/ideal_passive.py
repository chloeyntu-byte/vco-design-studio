"""Moved to vco_studio/kernel/ideal_passive.py; this file keeps the old import path."""
import sys
from .kernel import ideal_passive

sys.modules[__name__] = ideal_passive
