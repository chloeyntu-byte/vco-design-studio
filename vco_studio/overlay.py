"""Optional private overlay root: a directory laid out like the repository (config/, data/, docs/, packs/, native/...)
that holds a site's own profile and data next to the shared code (docs/OVERLAY.md).

Found as ``$VCO_PRIVATE_ROOT`` (an empty value disables the overlay), else ``<repo>/private`` when that folder exists.
Nothing changes when there is no overlay root.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = 'VCO_PRIVATE_ROOT'


def root():
    """The overlay root (an existing directory) or None."""
    env = os.environ.get(ENV)
    if env is not None:
        if not env.strip():
            return None
        p = Path(env).expanduser()
        p = p if p.is_absolute() else ROOT / p
        return p if p.is_dir() else None
    cand = ROOT / 'private'
    return cand if cand.is_dir() else None


def path(rel):
    """``<overlay>/rel`` when it exists there, else ``<repo>/rel`` (which may not exist)."""
    r = root()
    if r is not None and (r / rel).exists():
        return r / rel
    return ROOT / rel


def dirs(rel):
    """Existing directories named ``rel`` in the repository and in the overlay root, repository first."""
    out = [ROOT / rel]
    r = root()
    if r is not None:
        out.append(r / rel)
    return [p for p in out if p.is_dir()]


def fallback(rel):
    """``<overlay>/rel`` for a repository-relative path missing in the repository, else None."""
    r = root()
    if r is None or Path(rel).is_absolute():
        return None
    p = r / rel
    return p if p.exists() else None


def repo_file(value):
    """A stored file reference: absolute as is; relative to the repository, or to the overlay root when the
    repository has no such file (a private model file a binding names as ``data/pdk_models/<file>``)."""
    p = Path(str(value))
    if p.is_absolute():
        return p
    if (ROOT / p).exists():
        return ROOT / p
    return fallback(str(value)) or ROOT / p


def describe():
    r = root()
    return {'root': str(r) if r else None, 'source': ('env ' + ENV) if os.environ.get(ENV) is not None else
            ('repository private/' if r else None)}
