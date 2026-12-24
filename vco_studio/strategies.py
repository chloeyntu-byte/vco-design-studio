"""Moved to vco_studio/autodesign/strategies.py; this file keeps the old import path."""
import sys
from .autodesign import strategies

sys.modules[__name__] = strategies
