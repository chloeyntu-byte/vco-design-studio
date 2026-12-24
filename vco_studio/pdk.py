"""Moved to vco_studio/kernel/pdk.py; this file keeps the old import path."""
import sys
from .kernel import pdk

sys.modules[__name__] = pdk
