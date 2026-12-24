"""Moved to vco_studio/autodesign/tailsel.py; this file keeps the old import path."""
import sys
from .autodesign import tailsel

sys.modules[__name__] = tailsel
