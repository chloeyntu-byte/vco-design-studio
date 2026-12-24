"""Moved to vco_studio/kernel/site.py; this file keeps the old import path."""
import sys
from .kernel import site

sys.modules[__name__] = site
