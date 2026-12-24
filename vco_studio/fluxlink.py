"""Moved to vco_studio/kernel/fluxlink.py; this file keeps the old import path."""
import sys
from .kernel import fluxlink

sys.modules[__name__] = fluxlink
