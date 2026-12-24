"""Moved to vco_studio/kernel/receiptio.py; this file keeps the old import path."""
import sys
from .kernel import receiptio

sys.modules[__name__] = receiptio
