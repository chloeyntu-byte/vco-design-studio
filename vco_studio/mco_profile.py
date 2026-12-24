"""Moved to vco_studio/kernel/mco_profile.py; this file keeps the old import path."""
import sys
from .kernel import mco_profile

sys.modules[__name__] = mco_profile
