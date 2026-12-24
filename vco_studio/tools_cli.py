"""Moved to vco_studio/studio/tools_cli.py; this file keeps the old import path."""
import sys
from .studio import tools_cli

sys.modules[__name__] = tools_cli
