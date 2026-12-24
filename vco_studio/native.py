"""Moved to vco_studio/kernel/native.py; this file keeps the old import path."""
import sys
from .kernel import native

sys.modules[__name__] = native
if __name__ == '__main__':
    raise SystemExit(native.main())
