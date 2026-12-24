"""Moved to vco_studio/measure/cmtest.py; this file keeps the old import path."""
import sys
from .measure import cmtest

sys.modules[__name__] = cmtest
