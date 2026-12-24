"""Moved to vco_studio/kernel/hierarchy.py; this file keeps the old import path."""
import sys
from .kernel import hierarchy

sys.modules[__name__] = hierarchy
