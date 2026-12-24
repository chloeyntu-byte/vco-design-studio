"""Moved to vco_studio/delivery/chain.py; this file keeps the old import path."""
import sys
from .delivery import chain

sys.modules[__name__] = chain
