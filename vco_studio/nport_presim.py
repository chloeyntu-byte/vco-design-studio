"""Moved to vco_studio/kernel/nport_presim.py; this file keeps the old import path."""
import sys
from .kernel import nport_presim

sys.modules[__name__] = nport_presim
if __name__ == '__main__':
    raise SystemExit(nport_presim.main())
