"""Moved to vco_studio/autodesign/flowopts.py; this file keeps the old import path."""
import sys
from .autodesign import flowopts

sys.modules[__name__] = flowopts
