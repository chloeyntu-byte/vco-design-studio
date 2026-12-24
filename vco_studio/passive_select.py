"""Moved to vco_studio/kernel/passive_select.py; this file keeps the old import path."""
import sys
from .kernel import passive_select

sys.modules[__name__] = passive_select
