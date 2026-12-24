"""Moved to vco_studio/kernel/resistors.py; this file keeps the old import path."""
import sys
from .kernel import resistors

sys.modules[__name__] = resistors
