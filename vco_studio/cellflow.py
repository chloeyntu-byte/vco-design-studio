"""Moved to vco_studio/autodesign/cellflow.py; this file keeps the old import path."""
import sys
from .autodesign import cellflow

sys.modules[__name__] = cellflow
