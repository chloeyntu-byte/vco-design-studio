"""Moved to vco_studio/studio/tool_exchange.py; this file keeps the old import path."""
import sys
from .studio import tool_exchange

sys.modules[__name__] = tool_exchange
if __name__ == '__main__':
    raise SystemExit(tool_exchange.main())
