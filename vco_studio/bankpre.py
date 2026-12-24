"""Moved to vco_studio/measure/bankpre.py; this file keeps the old import path."""
import sys
from .measure import bankpre

sys.modules[__name__] = bankpre
