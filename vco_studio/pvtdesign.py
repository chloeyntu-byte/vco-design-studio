"""Moved to vco_studio/autodesign/pvtdesign.py; this file keeps the old import path."""
import sys
from .autodesign import pvtdesign

sys.modules[__name__] = pvtdesign
