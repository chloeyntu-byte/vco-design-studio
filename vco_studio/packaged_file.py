"""Moved to vco_studio/kernel/packaged_file.py; this file keeps the old import path."""
import sys
from .kernel import packaged_file

sys.modules[__name__] = packaged_file
