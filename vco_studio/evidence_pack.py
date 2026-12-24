"""Moved to vco_studio/autodesign/evidence_pack.py; this file keeps the old import path."""
import sys
from .autodesign import evidence_pack

sys.modules[__name__] = evidence_pack
