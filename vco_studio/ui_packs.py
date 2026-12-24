"""Moved to vco_studio/studio/ui_packs.py; this file keeps the old import path."""
import sys
from .studio import ui_packs

sys.modules[__name__] = ui_packs
