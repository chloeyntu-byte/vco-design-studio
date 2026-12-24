"""Moved to vco_studio/kernel/runner.py; this file keeps the old import path."""
import sys
from .kernel import runner

sys.modules[__name__] = runner
