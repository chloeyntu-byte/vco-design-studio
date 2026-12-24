"""Moved to vco_studio/kernel/toolrun.py; this file keeps the old import path."""
import sys
from .kernel import toolrun

sys.modules[__name__] = toolrun
if __name__ == '__main__':
    raise SystemExit(toolrun.main())
