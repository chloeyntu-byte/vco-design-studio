"""The two executing tools of the measure layer, found through the site profile and imported read-only.

``tools.tbgen`` (VCO TB Generator, package ``vco_tbgen``) and ``tools.caplab`` (Tank Scan Lab, package ``caplab``).
The loading rule is the one of ``vco_studio.studio.integrations._module``, repeated here because the measure layer does not
import ``integrations``: the tool root goes on ``sys.path`` only for the import, the tool's bytecode is not written,
and a module of that name that comes from another folder is refused.
"""
import hashlib
import importlib
import subprocess
import sys
import threading
from pathlib import Path

PACKAGES = {'tbgen': 'vco_tbgen', 'caplab': 'caplab'}
_IMPORT_LOCK = threading.RLock()
_ROOTS = {}


class ToolMissing(RuntimeError):
    """The site profile names no usable folder for a tool."""


class ToolTooOld(RuntimeError):
    """The installed tool is older than what a request of the measure layer needs."""


TITLES = {'tbgen': 'VCO TB Generator', 'caplab': 'Tank Scan Lab'}


def version_tuple(text):
    """'1.5.4' -> (1, 5, 4); a part that is no number counts as 0."""
    out = []
    for part in str(text or '0').split('.'):
        digits = ''
        for ch in part.strip():
            if not ch.isdigit():
                break
            digits += ch
        out.append(int(digits) if digits else 0)
    return tuple(out)


def at_least(found, minimum):
    a, b = version_tuple(found), version_tuple(minimum)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) >= b + (0,) * (width - len(b))


def require(tool, minimum, what, found=None):
    """Raise ToolTooOld unless the tool (its identity ``found``, default: the installed one) is at least version
    ``minimum``; ``what`` names what needs it."""
    found = found if found is not None else identity(tool)
    if not at_least(found.get('version'), minimum):
        raise ToolTooOld('%s %s at %s is too old for %s: version %s or newer is needed (site profile tools.%s)'
                         % (TITLES[tool], found.get('version'), found.get('root'), what, minimum, tool))


def require_command(command, hint='', **minimum):
    """Refuse a command before it writes a file or starts a solver when a tool it runs is missing or too old
    (``minimum``: tool -> version). The refusal is a missing dependency of the command line (exit code 2)."""
    from ..kernel.exttools import ToolMissing as Missing
    for tool, version in minimum.items():
        need = 'launch %s runs %s %s or newer (site profile tools.%s)' % (command, TITLES[tool], version, tool)
        tail = '; ' + hint if hint else ''
        try:
            found = identity(tool)
        except (ToolMissing, ImportError) as exc:
            raise Missing('%s: not found (%s)%s' % (need, str(exc)[:200], tail)) from exc
        if not at_least(found.get('version'), version):
            raise Missing('%s: %s is installed at %s%s' % (need, found.get('version'), found.get('root'), tail))


def root(tool):
    """Folder of a tool: ``tools.<tool>`` of the site profile."""
    if tool not in PACKAGES:
        raise ValueError('unknown tool ' + str(tool))
    if tool in _ROOTS:
        return _ROOTS[tool]
    from ..kernel import site
    path = site.tool_path(tool)
    if path is None or not (Path(path) / PACKAGES[tool] / '__init__.py').is_file():
        raise ToolMissing('%s not found: set tools.%s in the site profile (now: %s)' % (PACKAGES[tool], tool, path))
    return Path(path).resolve()


def use_root(tool, path):
    """Point a tool at another folder for this process (tests, a development copy); None restores the site profile."""
    if path is None:
        _ROOTS.pop(tool, None)
    else:
        _ROOTS[tool] = Path(path).resolve()


def module(tool, name=None):
    """A module of a tool (default: its package), imported from the tool folder (rule of integrations._module)."""
    folder = root(tool)
    name = name or PACKAGES[tool]
    with _IMPORT_LOCK:
        prior = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(folder))
        try:
            mod = importlib.import_module(name)
            if not Path(mod.__file__).resolve().is_relative_to(folder):
                raise RuntimeError('Module identity collision: %s comes from %s, not from %s' % (name, mod.__file__, folder))
            return mod
        finally:
            sys.path.remove(str(folder))
            sys.dont_write_bytecode = prior


def _commit(folder):
    try:
        out = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=str(folder), capture_output=True, text=True, timeout=10)
        return (out.stdout.strip() or None) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def identity(tool, _cache={}):
    """{'tool', 'version', 'root', 'commit'} of a tool.  The version is the tool's own (``vco_tbgen.__version__``,
    the API version of Tank Scan Lab); without a git commit the SHA-256 over the modules of its package stands in
    (``entry_sha256``)."""
    folder = root(tool)
    if (tool, folder) in _cache:
        return dict(_cache[(tool, folder)])
    if tool == 'tbgen':
        package = module(tool)
        out = {'tool': 'vco-tb-generator', 'version': str(package.__version__)}
        entry = Path(package.__file__)
    else:
        scan = module(tool, 'caplab.tank_scan')
        out = {'tool': 'tank-scan-lab', 'version': str(getattr(scan, 'API_VERSION', '0'))}
        entry = Path(module(tool, 'caplab.api').__file__)
    out['root'] = str(folder)
    out['commit'] = _commit(folder) if (folder / '.git').exists() else None
    if out['commit'] is None:
        # an installation without version control: the content of the package's modules stands in for the commit
        digest = hashlib.sha256()
        for path in sorted(entry.parent.glob('*.py')):
            digest.update(path.name.encode() + b'\0' + path.read_bytes() + b'\0')
        out['entry_sha256'] = digest.hexdigest()
    _cache[(tool, folder)] = out
    return dict(out)
