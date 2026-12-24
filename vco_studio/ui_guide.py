"""Moved to vco_studio/studio/ui_guide.py; this file keeps the old import path."""
import sys
from .studio import ui_guide

sys.modules[__name__] = ui_guide
