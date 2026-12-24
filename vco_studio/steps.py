"""Moved to vco_studio/autodesign/steps.py; this file keeps the old import path."""
import sys
from .autodesign import steps

sys.modules[__name__] = steps
