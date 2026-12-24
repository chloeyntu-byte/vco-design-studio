"""Moved to vco_studio/kernel/pdkparams.py; this file keeps the old import path."""
import sys
from .kernel import pdkparams

sys.modules[__name__] = pdkparams
