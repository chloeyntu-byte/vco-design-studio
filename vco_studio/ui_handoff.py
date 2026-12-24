"""Moved to vco_studio/studio/ui_handoff.py; this file keeps the old import path."""
import sys
from .studio import ui_handoff

sys.modules[__name__] = ui_handoff
