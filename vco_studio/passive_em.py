"""Moved to vco_studio/kernel/passive_em.py; this file keeps the old import path."""
import sys
from .kernel import passive_em

sys.modules[__name__] = passive_em
