"""Hierarchy modes of a generated design and the magnetic ground-pin rule (docs/SCHEMATIC.md, docs/PASSIVE.md).

This release exports the packaged hierarchy (``flat``: one top cell with the reusable sub-cells of docs/SCHEMATIC.md).
The Active_TOP / Passive_TOP split is part of the layout chain and is not included; asking for it is an error.
"""
import hashlib
import json

FLAT, SPLIT = 'flat', 'split'
HIERARCHIES = (FLAT,)
GROUND_PORT = 'GND'          # magnetic port revision 2: a shielded magnet cell's ground terminal
PGS_PIN = 'PGS_GND'


def mode_of(graph=None, override=None):
    """'flat': an explicit override wins, else the design's ``hierarchy`` (graph.json), else flat. A split design
    (made by a layout-chain installation) is refused with a clear message."""
    v = override or (graph or {}).get('hierarchy') or FLAT
    if v == SPLIT:
        raise ValueError('hierarchy split (Active_TOP / Passive_TOP) belongs to the layout chain, which is not part of '
                         'this release; use the packaged (flat) hierarchy')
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
