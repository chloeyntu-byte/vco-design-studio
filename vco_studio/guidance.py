"""Moved to vco_studio/autodesign/guidance.py; this file keeps the old import path."""
import sys
from .autodesign import guidance

sys.modules[__name__] = guidance
