"""Moved to vco_studio/kernel/array_scaling.py; this file keeps the old import path."""
import sys
from .kernel import array_scaling

sys.modules[__name__] = array_scaling
