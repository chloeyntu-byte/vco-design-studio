"""Moved to vco_studio/studio/tb_launch.py; this file keeps the old import path."""
import sys
from .studio import tb_launch

sys.modules[__name__] = tb_launch
