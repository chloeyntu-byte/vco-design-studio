"""Locate another tool's folder without hard-coded paths (generalised from public DS ``fluxlink.discover``).

Order: the first environment variable of ``env_vars`` that is set (set but empty = the tool is disabled), then the
explicit ``configured`` value (site / profile entry), then sibling folders of ``start`` (default: the parent of
the calling tool's folder) whose name matches ``sibling_names`` (fnmatch patterns, in order; of versioned release
folders such as ``flux-studio-1.3.10`` the newest first, before the unversioned folder). A candidate counts only
when ``marker_file`` exists in it (e.g. ``flux_api.py``).
"""
import fnmatch
import os
import re
from pathlib import Path

_VERSION = re.compile(r'[-_.]v?(\d+(?:\.\d+)+)(?=$|[-_])')


def _rank(name):
    m = _VERSION.search(name)
    base = name[:m.start()] if m else name
    version = tuple(int(x) for x in m.group(1).split('.')) if m else ()
    return (base.lower(), not version, tuple(-x for x in version), name)


def is_tool(folder, marker_file):
    try:
        return folder is not None and (marker_file is None and Path(folder).is_dir()
                                       or marker_file is not None and (Path(folder) / marker_file).is_file())
    except OSError:
        return False


def find_tool(name, env_vars=(), sibling_names=(), marker_file=None, start=None, configured=None, environ=None):
    """{'tool', 'path' (str or None), 'source', 'candidates': [{path, source, ok}], 'ambiguous': [paths]}.

    ``source`` is 'env <VAR>', 'configured', 'sibling folder', 'disabled' (an env var set to '') or None."""
    environ = os.environ if environ is None else environ
    out = {'tool': name, 'path': None, 'source': None, 'candidates': [], 'ambiguous': []}
    ordered = []
    for var in env_vars:
        value = environ.get(var)
        if value is None:
            continue
        if not value.strip():
            out['source'] = 'disabled'
            out['candidates'].append({'path': '', 'source': 'env %s' % var, 'ok': False})
            return out
        ordered.append((Path(value).expanduser().resolve(), 'env %s' % var))
        break
    if configured:
        ordered.append((Path(str(configured)).expanduser().resolve(), 'configured'))
    siblings = []
    if start is not None and sibling_names:
        start = Path(start).resolve()
        parent = start.parent
        try:
            names = sorted(p.name for p in parent.iterdir() if p.is_dir() and p != start)
        except OSError:
            names = []
        for pattern in sibling_names:
            for n in sorted((n for n in names if fnmatch.fnmatch(n, pattern)), key=_rank):
                p = parent / n
                if p not in siblings and is_tool(p, marker_file):
                    siblings.append(p)
    ordered += [(p, 'sibling folder') for p in siblings]
    for path, source in ordered:
        ok = is_tool(path, marker_file)
        out['candidates'].append({'path': str(path), 'source': source, 'ok': ok})
        if ok and out['path'] is None:
            out['path'], out['source'] = str(path), source
    if out['source'] == 'sibling folder' and len(siblings) > 1:
        out['ambiguous'] = [str(p) for p in siblings]
    return out
