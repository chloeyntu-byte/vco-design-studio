"""Machine profile and path resolution.

Every host-specific path (Python, Spectre, Cadence env script, knowledge base,
external tools, legacy runtime locations) comes from ONE place:

  1. the JSON file named by $VCO_SITE (when that file exists), else
  2. <repo>/config/site.json, else
  3. <overlay root>/config/site.json (vco_studio.kernel.overlay, docs/OVERLAY.md), else
  4. built-in neutral defaults (PATH discovery only).

Individual keys can be overridden with environment variables
(VCO_SPECTRE, VCO_CADENCE_ENV, VCO_RUNS_ROOT, VCO_KB_COMMAND).

Data files may store paths as tokens ``@name/rest`` where ``name`` is a key of
``path_map``; legacy absolute paths are remapped through ``legacy_prefixes`` so a
moved installation keeps resolving its evidence.
"""
from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def version():
    try:
        return (ROOT / 'VERSION').read_text().strip()
    except OSError:
        return 'unknown'


@functools.lru_cache(maxsize=1)
def load():
    path, missing = _site_file()
    data = {}
    if path is not None:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        data['_file'] = str(Path(path).resolve())
    if missing:
        data['_missing'] = missing
    data.setdefault('path_map', {})
    data['path_map'].setdefault('repo', str(ROOT))
    data.setdefault('legacy_prefixes', {})
    data.setdefault('tools', {})
    data.setdefault('kb', {})
    wrapper = os.environ.get('VCO_COMMAND_WRAPPER')
    if wrapper is not None:
        # tool contract v1.5: the caller's lock prefix (--command-wrapper) replaces the site sim_lock_command for the
        # external commands (Virtuoso, Spectre); an empty value runs them without a wrapper (no prefix at all)
        data['site_sim_lock_command'] = data.get('sim_lock_command')
        data['sim_lock_command'] = parse_wrapper(wrapper)
        data['command_wrapper'] = 'VCO_COMMAND_WRAPPER'
    lock = data.get('sim_lock_command')
    if isinstance(lock, (list, tuple)) and lock:
        # {resource} (contract v1.5 item 4): sim_lock_command as read by the solver paths is the Spectre prefix;
        # runner.site_lock(resource=...) builds the prefix of the other resources (virtuoso) from the raw form
        from .vendored import command_wrapper
        data['sim_lock_command_raw'] = [str(x) for x in lock]
        data['sim_lock_command'] = command_wrapper.prefix('spectre', None, spec=data['sim_lock_command_raw'])
    return data


def fill_environment(env=None):
    """Set the variables of the site key ``ui_environment`` that ``env`` (default: this process) does not have, and
    return it. A window opened from a desktop has none of the variables a shell or an agent sets, for example the holder
    name the site's lock command asks for."""
    env = os.environ if env is None else env
    for key, value in (load().get('ui_environment') or {}).items():
        env.setdefault(key, str(value))
    return env


def solver_environment(env=None):
    """Set the variables of the site key ``solver_environment`` that ``env`` (default: this process) does not have, and return
    it: what the solver needs on this host. Called by every command, whose child processes inherit them."""
    env = os.environ if env is None else env
    for key, value in (load().get('solver_environment') or {}).items():
        env.setdefault(key, str(value))
    return env


def parse_wrapper(text):
    """argv of a --command-wrapper / VCO_COMMAND_WRAPPER value (a JSON array or a shell-style string, the vendored
    vco-shared ``edautil.command_wrapper`` rules); None when empty (no prefix)."""
    from .vendored import command_wrapper
    return command_wrapper.parse(text) or None


def _site_file():
    """(path or None, [named files that do not exist]) of the site profile in effect."""
    from . import overlay
    cands = [os.environ.get('VCO_SITE'), str(ROOT / 'config' / 'site.json')]
    r = overlay.root()
    if r is not None:
        cands.append(str(r / 'config' / 'site.json'))
    missing = []
    for i, c in enumerate(cands):
        if not c:
            continue
        if Path(c).is_file():
            return c, missing
        if i == 0:
            missing.append(c)
    return None, missing


def reset_cache():
    load.cache_clear()


def resolve(path):
    """Resolve a stored path (token, legacy absolute, or plain) to a usable Path."""
    if path is None:
        return None
    text = str(path)
    if text.startswith(('pack:', 'core:')):
        from .packs import resolve as pack_resolve
        return pack_resolve(text)
    s = load()
    if text.startswith('@'):
        name, _, rest = text[1:].partition('/')
        base = s['path_map'].get(name)
        if base is None:
            raise ValueError('Unknown path token @%s (define it in site path_map)' % name)
        return Path(base) / rest if rest else Path(base)
    p = Path(text)
    if p.is_absolute() and not p.exists():
        for old, new in sorted(s['legacy_prefixes'].items(), key=lambda kv: -len(kv[0])):
            if text == old or text.startswith(old.rstrip('/') + '/'):
                target = Path(_expand(new)) / text[len(old.rstrip('/')) + 1:] if text != old else Path(_expand(new))
                if target.exists():
                    return target
    if not p.exists() and not (ROOT / p).exists():
        # a repository file (relative, or absolute under this checkout) that lives in the private overlay root
        from . import overlay
        rel = text if not p.is_absolute() else (p.relative_to(ROOT).as_posix() if ROOT in p.parents else None)
        hit = overlay.fallback(rel) if rel else None
        if hit is not None:
            return hit
    if not p.exists() and not (ROOT / p).exists():
        # a structure file that moved into a structure pack (data/topologies/..., data/schematic/<family>/...,
        # data/papers/figures/..., data/reference_baselines/...): alias table of the installed packs
        from .packs import legacy_ref, resolve as pack_resolve
        ref = legacy_ref(text)
        if ref:
            return pack_resolve(ref)
    return p


def _expand(value):
    return str(ROOT) if value == '@repo' else str(value).replace('@repo', str(ROOT))


def tokenize(path):
    """Inverse of resolve for writing portable data: longest matching path_map prefix wins."""
    text = str(Path(path).resolve())
    best = None
    for name, base in load()['path_map'].items():
        b = str(Path(base).resolve()) if Path(base).exists() else str(base)
        if text == b or text.startswith(b.rstrip('/') + '/'):
            if best is None or len(b) > len(best[1]):
                best = (name, b)
    if best is None:
        return text
    rest = text[len(best[1]):].lstrip('/')
    return '@' + best[0] + ('/' + rest if rest else '')


def python():
    return os.environ.get('VCO_STUDIO_PYTHON') or load().get('python') or sys.executable


def spectre():
    for cand in (os.environ.get('VCO_SPECTRE'), load().get('spectre'), shutil.which('spectre')):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def cadence_env():
    cand = os.environ.get('VCO_CADENCE_ENV') or load().get('cadence_env')
    return str(cand) if cand and Path(cand).is_file() else None


def runs_root():
    return Path(os.environ.get('VCO_RUNS_ROOT') or load().get('runs_root') or (Path.cwd() / 'vco-runs'))


def tool_path(name):
    value = load()['tools'].get(name)
    if isinstance(value, dict):          # {"root": ..., ...} entries
        value = value.get('root')
    return Path(_expand(value)) if value else None


def kb_command():
    env = os.environ.get('VCO_KB_COMMAND')
    if env:
        return shlex.split(env)
    kb = load().get('kb', {})
    if kb.get('enabled', True) is False:
        return None
    cmd = kb.get('command')
    if not cmd:
        return None
    cmd = [cmd] if isinstance(cmd, str) else list(cmd)
    return cmd if Path(cmd[0]).exists() else None


def evidence_indexes():
    files = load().get('evidence_indexes', [])
    out = []
    for f in files:
        p = resolve(f)
        out.append(p if p.is_absolute() else ROOT / p)
    return out


def evidence_failure_files():
    """Optional user JSONL ledgers of failed attempts, resolved like evidence indexes."""
    out = []
    for file in load().get('evidence_failure_files', []):
        path = resolve(file)
        out.append(path if path.is_absolute() else ROOT / path)
    return out


def _overlay():
    from . import overlay
    return overlay.describe()


def describe():
    s = load()
    return {
        'version': version(),
        'program': str(ROOT),
        'site_file': s.get('_file'),
        'site_file_missing': s.get('_missing') or [],
        'overlay': _overlay(),
        'site_name': s.get('name'),
        'python': python(),
        'spectre': spectre(),
        'cadence_env': cadence_env(),
        'runs_root': str(runs_root()),
        'kb_command': kb_command(),
        'tools': {k: str(tool_path(k)) for k in s['tools'] if tool_path(k) is not None},
        'evidence_indexes': [str(p) for p in evidence_indexes()],
        'evidence_failure_files': [str(p) for p in evidence_failure_files()],
        'binding_dirs': [{'path': str(d), 'source': src} for d, src in _binding_dirs()],
        'pdks': _pdk_ids(),
        'pdk_workspaces': dict(s.get('pdk_workspaces') or {}),
    }


def _binding_dirs():
    from .pdkreg import binding_dirs
    return binding_dirs()


def _pdk_ids():
    from .pdkreg import ids
    return list(ids())
