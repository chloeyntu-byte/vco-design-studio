"""Moved to vco_studio/autodesign/flowstatus.py; this file keeps the old import path."""
import sys
from .autodesign import flowstatus

sys.modules[__name__] = flowstatus
