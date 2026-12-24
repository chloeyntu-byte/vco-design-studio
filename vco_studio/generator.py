"""Moved to vco_studio/kernel/generator.py; this file keeps the old import path."""
import sys
from .kernel import generator

sys.modules[__name__] = generator
