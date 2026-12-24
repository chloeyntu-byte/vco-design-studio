"""Moved to vco_studio/kernel/interface_v1.py; this file keeps the old import path."""
import sys
from .kernel import interface_v1

sys.modules[__name__] = interface_v1
