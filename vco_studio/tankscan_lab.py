"""Moved to vco_studio/measure/tankscan_lab.py; this file keeps the old import path."""
import sys
from .measure import tankscan_lab

sys.modules[__name__] = tankscan_lab
