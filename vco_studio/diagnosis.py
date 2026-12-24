"""Moved to vco_studio/autodesign/diagnosis.py; this file keeps the old import path."""
import sys
from .autodesign import diagnosis

sys.modules[__name__] = diagnosis
