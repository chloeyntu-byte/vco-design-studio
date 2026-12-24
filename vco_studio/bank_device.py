"""Moved to vco_studio/kernel/bank_device.py; this file keeps the old import path."""
import sys
from .kernel import bank_device

sys.modules[__name__] = bank_device
