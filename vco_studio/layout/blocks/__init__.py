"""Generator protocol (L2): one Block class per module generator; see base.py and docs/LAYOUT.md "Architecture"."""
from .base import Block, Footprint, REGISTRY, footprint, make, register  # noqa: F401
from .gm import GM  # noqa: F401
from .gm_single import GMSingle  # noqa: F401
from .passive import Bias, Decap, FixedCap, SourceRow, SplitCap  # noqa: F401
from .magnetic import Magnetic  # noqa: F401
from .shield import Ring, Shield, Tap  # noqa: F401
from .sca import SCA  # noqa: F401
