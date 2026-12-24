"""Moved to vco_studio/measure/loopgain.py; this file keeps the old import path."""
import sys
from .measure import loopgain

sys.modules[__name__] = loopgain
