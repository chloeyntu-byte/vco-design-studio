"""Moved to vco_studio/autodesign/oscpower.py; this file keeps the old import path."""
import sys
from .autodesign import oscpower

sys.modules[__name__] = oscpower
