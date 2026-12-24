"""Moved to vco_studio/kernel/catalog.py; this file keeps the old import path."""
import sys
from .kernel import catalog

sys.modules[__name__] = catalog
