"""Moved to vco_studio/studio/handoff.py; this file keeps the old import path."""
import sys
from .studio import handoff

sys.modules[__name__] = handoff
