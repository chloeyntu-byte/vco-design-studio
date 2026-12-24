"""Moved to vco_studio/measure/pvtcond.py; this file keeps the old import path."""
import sys
from .measure import pvtcond

sys.modules[__name__] = pvtcond
