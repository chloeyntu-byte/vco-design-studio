"""Moved to vco_studio/delivery/stages.py; this file keeps the old import path."""
import sys
from .delivery import stages

sys.modules[__name__] = stages
