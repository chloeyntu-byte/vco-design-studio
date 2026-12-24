"""Moved to vco_studio/studio/ui_worklib.py; this file keeps the old import path."""
import sys
from .studio import ui_worklib

sys.modules[__name__] = ui_worklib
