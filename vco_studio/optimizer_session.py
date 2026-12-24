"""Moved to vco_studio/studio/optimizer_session.py; this file keeps the old import path."""
import sys
from .studio import optimizer_session

sys.modules[__name__] = optimizer_session
