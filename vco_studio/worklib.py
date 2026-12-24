"""Moved to vco_studio/kernel/worklib.py; this file keeps the old import path."""
import sys
from .kernel import worklib

sys.modules[__name__] = worklib
