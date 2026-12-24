"""Moved to vco_studio/studio/ui_widgets.py; this file keeps the old import path."""
import sys
from .studio import ui_widgets

sys.modules[__name__] = ui_widgets
