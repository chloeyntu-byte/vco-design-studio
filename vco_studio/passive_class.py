"""Moved to vco_studio/kernel/passive_class.py; this file keeps the old import path."""
import sys
from .kernel import passive_class

sys.modules[__name__] = passive_class
