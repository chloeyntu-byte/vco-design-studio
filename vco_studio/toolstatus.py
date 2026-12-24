"""Moved to vco_studio/kernel/toolstatus.py; this file keeps the old import path."""
import sys
from .kernel import toolstatus

sys.modules[__name__] = toolstatus
