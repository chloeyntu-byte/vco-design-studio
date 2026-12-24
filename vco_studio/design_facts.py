"""Moved to vco_studio/kernel/design_facts.py; this file keeps the old import path."""
import sys
from .kernel import design_facts

sys.modules[__name__] = design_facts
