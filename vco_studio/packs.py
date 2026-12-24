"""Moved to vco_studio/kernel/packs.py; this file keeps the old import path."""
import sys
from .kernel import packs

sys.modules[__name__] = packs
