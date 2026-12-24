"""Moved to vco_studio/measure/characterize.py; this file keeps the old import path."""
import sys
from .measure import characterize

sys.modules[__name__] = characterize
