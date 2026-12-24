"""Moved to vco_studio/kernel/modules.py; this file keeps the old import path."""
import sys
from .kernel import modules

sys.modules[__name__] = modules
