"""Moved to vco_studio/autodesign/sizing.py; this file keeps the old import path."""
import sys
from .autodesign import sizing

sys.modules[__name__] = sizing
