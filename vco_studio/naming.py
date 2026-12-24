"""Moved to vco_studio/kernel/naming.py; this file keeps the old import path."""
import sys
from .kernel import naming

sys.modules[__name__] = naming
