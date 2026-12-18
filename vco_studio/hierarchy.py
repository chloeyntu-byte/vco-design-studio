"""Hierarchy selection and shared magnetic ground rules."""
import hashlib
import json

FLAT, SPLIT = 'flat', 'split'
HIERARCHIES = (FLAT, SPLIT)
GROUND_PORT = 'GND'          # magnetic port revision 2: a shielded magnet cell's ground terminal
PGS_PIN = 'PGS_GND'


def mode_of(graph=None, override=None):
    """'flat' | 'split': an explicit override (CLI --hierarchy / options design.hierarchy) wins, else the design's
    ``hierarchy`` (graph.json; written only for split), else flat."""
    v = override or (graph or {}).get('hierarchy') or FLAT
    if v not in HIERARCHIES:
        raise ValueError('hierarchy must be one of %s, got %r' % (' | '.join(HIERARCHIES), v))
    return v


def shielded(params):
    """Magnetic port revision 2 (docs/PASSIVE.md "GND pin"): does a magnet carry a PGS or a GND ring? An absent switch
    means on. Decided from the magnet's parameters only (never its structure or PDK)."""
    params = params or {}
    return bool(params.get('pgs_enabled', True)) or bool(params.get('ring_enabled', True))


def canonical(obj):
    """Canonical JSON of a record section: ``revision`` / ``hash`` dropped at the top level, sorted keys, compact."""
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in ('revision', 'hash')}
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def section_hash(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()
