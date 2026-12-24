"""``python -m vco_studio.autodesign``: the same command line as ``./autodesign`` (vco_studio/autodesign_cli.py)."""
from ..kernel.common import optional

# the command line sits above the layers (it reaches the registry of all commands), so it is looked up, not imported
raise SystemExit(optional('autodesign_cli').main())
