"""Moved to vco_studio/delivery/postcal.py; this file keeps the old import path."""
import sys
from .delivery import postcal

sys.modules[__name__] = postcal
if __name__ == '__main__':
    raise SystemExit(postcal.main())
