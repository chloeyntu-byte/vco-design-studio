"""Moved to vco_studio/kernel/simulator.py; this file keeps the old import path."""
import sys
from .kernel import simulator

sys.modules[__name__] = simulator
