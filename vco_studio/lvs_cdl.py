"""Moved to vco_studio/kernel/lvs_cdl.py; this file keeps the old import path."""
import sys
from .kernel import lvs_cdl

sys.modules[__name__] = lvs_cdl
