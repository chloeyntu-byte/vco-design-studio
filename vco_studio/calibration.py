"""Moved to vco_studio/delivery/calibration.py; this file keeps the old import path."""
import sys
from .delivery import calibration

sys.modules[__name__] = calibration
