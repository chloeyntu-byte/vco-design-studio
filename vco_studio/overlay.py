"""Moved to vco_studio/kernel/overlay.py; this file keeps the old import path."""
import sys
from .kernel import overlay

sys.modules[__name__] = overlay
