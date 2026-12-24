"""Moved to vco_studio/studio/ui_commands.py; this file keeps the old import path."""
import sys
from .studio import ui_commands

sys.modules[__name__] = ui_commands
