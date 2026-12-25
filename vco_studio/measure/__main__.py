"""``python -m vco_studio.measure``: the same command line as ``./measure`` (vco_studio/measure_cli.py)."""
from ..kernel.common import optional

# the command line sits above the layers (it uses the error form of launch), so it is looked up, not imported
raise SystemExit(optional('measure_cli').main())
