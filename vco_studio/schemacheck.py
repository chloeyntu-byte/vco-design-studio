"""Moved to vco_studio/kernel/schemacheck.py; this file keeps the old import path."""
import sys
from .kernel import schemacheck

sys.modules[__name__] = schemacheck
