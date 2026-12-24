"""Moved to vco_studio/measure/caplab_export.py; this file keeps the old import path."""
import sys
from .measure import caplab_export

sys.modules[__name__] = caplab_export
