"""Moved to vco_studio/kernel/device_params.py; this file keeps the old import path."""
import sys
from .kernel import device_params

sys.modules[__name__] = device_params
