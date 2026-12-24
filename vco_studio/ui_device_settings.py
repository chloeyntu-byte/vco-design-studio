"""Moved to vco_studio/studio/ui_device_settings.py; this file keeps the old import path."""
import sys
from .studio import ui_device_settings

sys.modules[__name__] = ui_device_settings
