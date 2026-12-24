"""Moved to vco_studio/studio/ui.py; this file keeps the old import path."""
import sys
from .studio import ui

sys.modules[__name__] = ui
