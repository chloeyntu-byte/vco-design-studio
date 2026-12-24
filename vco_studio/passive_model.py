"""Moved to vco_studio/kernel/passive_model.py; this file keeps the old import path."""
import sys
from .kernel import passive_model

sys.modules[__name__] = passive_model
