"""Moved to vco_studio/autodesign/select.py; this file keeps the old import path."""
import sys
from .autodesign import select

sys.modules[__name__] = select
