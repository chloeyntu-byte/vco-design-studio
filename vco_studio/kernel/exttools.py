"""Optional external Python tools of the site profile (``tools``): their folders and the read-only import of a module."""
from __future__ import annotations

import hashlib
import importlib
from pathlib import Path
import sys
import threading

TITLES = {'optimizer': 'Circuit optimizer', 'caplab': 'Cap Array Lab', 'z11': 'Z11 Studio', 'isf': 'ISF Explorer',
          'tbgen': 'VCO TB Generator'}
NAMES = tuple(TITLES)
# action of the Studio -> the tools it needs
NEEDS = {'caplab': ('caplab',), 'bank_ac': ('caplab',), 'optimizer': ('optimizer',), 'isf': ('tbgen', 'isf')}


class ToolMissing(ValueError):
    """An optional tool is not configured on this host."""


def _tool_roots():
    from . import site
    return {name: site.tool_path(name) or Path('/nonexistent/' + name) for name in NAMES}


TOOL_ROOTS = _tool_roots()
_IMPORT_LOCK = threading.RLock()


def root(tool):
    """The folder of ``tool`` on this host, else ToolMissing with the site key to set. The TB Generator is also found
    beside the Studio and where the user last chose it."""
    from . import site
    folder = site.tool_path(tool)
    if tool == 'tbgen' and not (folder and folder.is_dir()):
        from .common import optional
        launcher = optional('studio.tb_launch')
        folder = launcher.discover() if launcher is not None else None
    if folder and Path(folder).is_dir():
        return Path(folder).resolve()
    raise ToolMissing('%s is not available: %s. Set tools.%s to its folder in the site profile (docs/BINDINGS.md); '
                      'everything else in the Studio works without it'
                      % (TITLES[tool], 'no folder %s' % folder if folder else 'it is not configured', tool))


def require(action):
    """Refuse an action of the Studio (NEEDS) before it starts when one of its tools is missing."""
    for tool in NEEDS.get(action, ()):
        root(tool)


def module(tool, name):
    """Import ``name`` from the folder of ``tool`` without writing anything there."""
    folder = root(tool)
    with _IMPORT_LOCK:
        # Disable external tool bytecode writes, and never change their files/config.
        prior = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(folder))
        try:
            module = importlib.import_module(name)
            if not Path(module.__file__).resolve().is_relative_to(folder):
                raise RuntimeError('Module identity collision: ' + name)
            return module
        finally:
            sys.path.remove(str(folder))
            sys.dont_write_bytecode = prior


def source(module):
    """Name, file and hash of an imported tool module, for a receipt."""
    path = Path(module.__file__).resolve()
    return {'module': module.__name__, 'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
