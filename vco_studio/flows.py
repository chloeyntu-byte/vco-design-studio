"""Moved to vco_studio/autodesign/flows.py; this file keeps the old import path."""
import sys
from .autodesign import flows

sys.modules[__name__] = flows
