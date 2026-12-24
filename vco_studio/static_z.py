"""Moved to vco_studio/kernel/static_z.py; this file keeps the old import path."""
import sys
from .kernel import static_z

sys.modules[__name__] = static_z
