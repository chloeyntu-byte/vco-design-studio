"""Moved to vco_studio/measure/metricrules.py; this file keeps the old import path."""
import sys
from .measure import metricrules

sys.modules[__name__] = metricrules
