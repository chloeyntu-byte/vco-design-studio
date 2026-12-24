"""Moved to vco_studio/kernel/spec.py; this file keeps the old import path."""
import sys
from .kernel import spec

sys.modules[__name__] = spec
