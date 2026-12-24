"""Moved to vco_studio/studio/isf.py; this file keeps the old import path."""
import sys
from .studio import isf

sys.modules[__name__] = isf
