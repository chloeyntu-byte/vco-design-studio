"""Moved to vco_studio/kernel/modeldeps.py; this file keeps the old import path."""
import sys
from .kernel import modeldeps

sys.modules[__name__] = modeldeps
