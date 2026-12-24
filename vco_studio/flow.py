"""Moved to vco_studio/delivery/flow.py; this file keeps the old import path."""
import sys
from .delivery import flow

sys.modules[__name__] = flow
