"""Moved to vco_studio/kernel/common.py; this file keeps the old import path."""
import sys
from .kernel import common

sys.modules[__name__] = common
