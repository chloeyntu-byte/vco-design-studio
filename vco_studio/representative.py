"""Moved to vco_studio/delivery/representative.py; this file keeps the old import path."""
import sys
from .delivery import representative

sys.modules[__name__] = representative
