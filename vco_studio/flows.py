"""Moved to vco_studio/delivery/flows.py; this file keeps the old import path."""
import sys
from .delivery import flows

sys.modules[__name__] = flows
