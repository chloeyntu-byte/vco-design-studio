"""Moved to vco_studio/autodesign/advisor.py; this file keeps the old import path."""
import sys
from .autodesign import advisor

sys.modules[__name__] = advisor
