"""Moved to vco_studio/kernel/pn_check.py; this file keeps the old import path."""
import sys
from .kernel import pn_check

sys.modules[__name__] = pn_check
