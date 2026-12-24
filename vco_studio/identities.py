"""Moved to vco_studio/kernel/identities.py; this file keeps the old import path."""
import sys
from .kernel import identities

sys.modules[__name__] = identities
