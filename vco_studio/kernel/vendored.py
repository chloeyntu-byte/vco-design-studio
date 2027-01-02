"""Vendored libraries (``_vendor/`` at the repository root; README "Vendored libraries").

``_vendor/vco_shared`` is a verbatim copy of vco-shared (formats and algorithms every tool of the VCO layout chain
must reproduce bit for bit: vco.interface.v1 hash rule and split naming, cds.lib reading, Touchstone passivity, the
pack rules) and of the desktop theme. This
module puts that one ``_vendor`` folder on ``sys.path`` and checks that ``vco_shared`` really is the vendored copy,
never another checkout found elsewhere on the path. The copy is never edited: update it with vco-shared's
``tools/vendor.py`` and bump :data:`VCO_SHARED_VERSION`.
"""
import os
import sys

VENDOR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), '_vendor')
VCO_SHARED_VERSION = '0.3.14'

if VENDOR not in sys.path:
    sys.path.insert(0, VENDOR)

import vco_shared  # noqa: E402
from vco_shared import artifacts, packkit, vcoif, workflow  # noqa: E402,F401
from vco_shared.edautil import cdslib  # noqa: E402,F401
from vco_shared.edautil import command_wrapper  # noqa: E402,F401
from vco_shared.edautil import fileio, gitid, nograph_display  # noqa: E402,F401

PACKAGE = os.path.join(VENDOR, 'vco_shared')
if os.path.dirname(os.path.abspath(vco_shared.__file__)) != PACKAGE:
    raise ImportError('vco_shared was imported from %s, not from the vendored copy %s'
                      % (os.path.dirname(vco_shared.__file__), PACKAGE))
if vco_shared.__version__ != VCO_SHARED_VERSION:
    raise ImportError('vendored vco_shared is %s, DS expects %s' % (vco_shared.__version__, VCO_SHARED_VERSION))


def touchstone():
    """``vco_shared.touchstone`` (needs numpy, so it is imported only by the modules that use it)."""
    from vco_shared import touchstone as module
    return module


def __getattr__(name):
    """``fieldwork_tk``: ``vco_shared.uikit.fieldwork_tk``, the desktop theme of every tool. It needs tkinter, so it is
    imported on first use (the command line runs without)."""
    if name == 'fieldwork_tk':
        from vco_shared.uikit import fieldwork_tk
        return fieldwork_tk
    raise AttributeError(name)
