"""Moved to vco_studio/kernel/names_table.py; this file keeps the old import path."""
import sys
from .kernel import names_table

sys.modules[__name__] = names_table
