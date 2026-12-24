"""Optional external Python tools of the site profile (``tools``): their folders and the read-only import of a module."""
from __future__ import annotations

import hashlib
import importlib
from pathlib import Path
import sys
import threading

NAMES = ('optimizer', 'caplab', 'z11', 'isf', 'tbgen')


def _tool_roots():
    from . import site
    return {name: site.tool_path(name) or Path('/nonexistent/' + name) for name in NAMES}


TOOL_ROOTS = _tool_roots()
_IMPORT_LOCK = threading.RLock()


def module(tool, name):
    """Import ``name`` from the folder of ``tool`` without writing anything there."""
    root = TOOL_ROOTS[tool].resolve()
    with _IMPORT_LOCK:
        # Disable external tool bytecode writes, and never change their files/config.
        prior = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(root))
        try:
            module = importlib.import_module(name)
            if not Path(module.__file__).resolve().is_relative_to(root):
                raise RuntimeError('Module identity collision: ' + name)
            return module
        finally:
            sys.path.remove(str(root))
            sys.dont_write_bytecode = prior


def source(module):
    """Name, file and hash of an imported tool module, for a receipt."""
    path = Path(module.__file__).resolve()
    return {'module': module.__name__, 'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
