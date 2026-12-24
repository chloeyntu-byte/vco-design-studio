"""Moved to vco_studio/kernel/cdfprobe.py; this file keeps the old import path."""
import sys
from .kernel import cdfprobe

sys.modules[__name__] = cdfprobe
