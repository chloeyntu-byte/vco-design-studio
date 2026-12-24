"""Moved to vco_studio/autodesign/evidence.py; this file keeps the old import path."""
import sys
from .autodesign import evidence

sys.modules[__name__] = evidence
