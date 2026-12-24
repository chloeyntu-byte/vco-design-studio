"""Moved to vco_studio/autodesign/gainmodel.py; this file keeps the old import path."""
import sys
from .autodesign import gainmodel

sys.modules[__name__] = gainmodel
