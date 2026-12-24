"""Moved to vco_studio/kernel/graph_symbols.py; this file keeps the old import path."""
import sys
from .kernel import graph_symbols

sys.modules[__name__] = graph_symbols
