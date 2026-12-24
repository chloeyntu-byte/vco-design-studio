"""Moved to vco_studio/autodesign/knowledge.py; this file keeps the old import path."""
import sys
from .autodesign import knowledge

sys.modules[__name__] = knowledge
