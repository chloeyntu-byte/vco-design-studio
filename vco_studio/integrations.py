"""Moved to vco_studio/studio/integrations.py; this file keeps the old import path."""
import sys
from .studio import integrations

sys.modules[__name__] = integrations
