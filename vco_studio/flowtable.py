"""Moved to vco_studio/autodesign/flowtable.py; this file keeps the old import path."""
import sys
from .autodesign import flowtable

sys.modules[__name__] = flowtable
