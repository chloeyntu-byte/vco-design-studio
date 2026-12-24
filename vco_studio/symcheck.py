"""Moved to vco_studio/kernel/symcheck.py; this file keeps the old import path."""
import sys
from .kernel import symcheck

sys.modules[__name__] = symcheck
