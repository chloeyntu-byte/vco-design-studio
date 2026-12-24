"""Moved to vco_studio/autodesign/autosize.py; this file keeps the old import path."""
import sys
from .autodesign import autosize

sys.modules[__name__] = autosize
