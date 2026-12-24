"""Moved to vco_studio/studio/ui_devices.py; this file keeps the old import path."""
import sys
from .studio import ui_devices

sys.modules[__name__] = ui_devices
