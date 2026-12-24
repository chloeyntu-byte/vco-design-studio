"""Moved to vco_studio/autodesign/multistart.py; this file keeps the old import path."""
import sys
from .autodesign import multistart

sys.modules[__name__] = multistart
