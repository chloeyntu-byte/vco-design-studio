"""Which revision a tool runs: git commit of the tool folder itself, else its VERSION file (Flux ``flux_version``).

A tool folder inside another repository never reports that repository's commit: git is trusted only when its top
level is the folder itself. git 1.8 has no ``-C``, so commands run with cwd = the folder; ``GIT_*`` variables of
the caller are dropped.
"""
import json
import os
import subprocess
from pathlib import Path

VERSION_FILE_SCHEMA = 'vco.version.file.v1'


def _git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    try:
        done = subprocess.run(('git',) + args, cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout.decode('utf-8', 'replace').strip() if done.returncode == 0 else None


def git_identity(root):
    """{commit, dirty} when ``root`` is the top level of its own git checkout, else None. ``dirty`` ignores
    untracked files; None when git status failed."""
    root = Path(root).resolve()
    top = _git(root, 'rev-parse', '--show-toplevel')
    if not top:
        return None
    try:
        if Path(top).resolve() != root:
            return None
    except OSError:
        return None
    commit = _git(root, 'rev-parse', 'HEAD') or ''
    if len(commit) != 40:
        return None
    status = _git(root, 'status', '--porcelain', '--untracked-files=no')
    return dict(commit=commit, dirty=None if status is None else bool(status))


def identity(root, version_file=None):
    """{commit, dirty, source[, release]}: source 'git', 'VERSION' (packaged copy: JSON with a commit) or
    'unknown'."""
    found = git_identity(root)
    if found:
        return dict(found, source='git')
    path = Path(version_file) if version_file is not None else Path(root) / 'VERSION'
    try:
        stored = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(stored, dict):
            raise ValueError('VERSION is not an object')
    except (OSError, ValueError):
        return dict(commit=None, dirty=None, source='unknown')
    commit = stored.get('commit')
    commit = commit if isinstance(commit, str) and commit else None
    out = dict(commit=commit, dirty=stored.get('dirty') if commit else None, source='VERSION' if commit else 'unknown')
    if stored.get('release'):
        out['release'] = stored['release']
    return out


def version_file(root, release, schema=VERSION_FILE_SCHEMA):
    """Content of the VERSION file of a package built from ``root``."""
    found = git_identity(root)
    return dict(schema=schema, commit=found['commit'] if found else None, dirty=found['dirty'] if found else None,
                source='git' if found else 'unknown', release=release)
