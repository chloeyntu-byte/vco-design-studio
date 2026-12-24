"""Moved to vco_studio/kernel/cli_ext.py; this file keeps the old import path."""
import sys
from .kernel import cli_ext

sys.modules[__name__] = cli_ext
