"""Moved to vco_studio/studio/graphview.py; this file keeps the old import path."""
import sys
from .studio import graphview

sys.modules[__name__] = graphview
