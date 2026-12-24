"""Moved to vco_studio/kernel/exttools.py; this file keeps the old import path."""
import sys
from .kernel import exttools

sys.modules[__name__] = exttools
