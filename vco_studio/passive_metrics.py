"""Moved to vco_studio/kernel/passive_metrics.py; this file keeps the old import path."""
import sys
from .kernel import passive_metrics

sys.modules[__name__] = passive_metrics
