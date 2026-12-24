"""Moved to vco_studio/autodesign/step_knowledge.py; this file keeps the old import path."""
import sys
from .autodesign import step_knowledge

sys.modules[__name__] = step_knowledge
