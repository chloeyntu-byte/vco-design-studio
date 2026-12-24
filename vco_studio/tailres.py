"""Moved to vco_studio/kernel/tailres.py; this file keeps the old import path."""
import sys
from .kernel import tailres

sys.modules[__name__] = tailres
