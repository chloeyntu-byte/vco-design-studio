"""vco.interface.v1 hash rule: one implementation for DS, layout-gen, Flux and RCopt.

Section hash = sha256 of the canonical JSON of a section:
  * ``revision`` and ``hash`` dropped at the section's top level only;
  * every float snapped to the 0.005 um grid (``round(round(x / GRID) * GRID, 3) + 0.0``: three decimals, no
    negative zero); ints, bools, strings and None unchanged; tuples become lists;
  * ``json.dumps(..., sort_keys=True, separators=(',', ':'), default=str)``.

Bit-identical to Flux ``passive_top.digest``, public DS ``interface_v1.section_hash`` and private DS
``layout.hier.section_hash`` (golden vectors in ``golden/interface``). Public DS ``hierarchy.section_hash`` is a
different rule (no grid) and is deliberately not provided here.
"""
import hashlib
import json

SCHEMA = 'vco.interface.v1'
GRID = 0.005
SECTIONS = ('top', 'active', 'passive', 'top_assembly')


def snap(value, grid=GRID):
    """One layout coordinate on ``grid`` (6 decimals), as the layout generator draws it (private DS
    ``layout.pcells.snap``). Not the hash rule: use :func:`snap_tree` for hashing."""
    return round(round(value / grid) * grid, 6)


def snap_tree(value):
    """The hash rule's float snapping, applied recursively (``hier._snapv`` / Flux ``passive_top._grid``).
    NaN and infinities raise ValueError / OverflowError, exactly as the three original implementations do."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return round(round(value / GRID) * GRID, 3) + 0.0
    if isinstance(value, dict):
        return {k: snap_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [snap_tree(v) for v in value]
    return value


def canonical_tree(obj):
    """The object that is serialised: section-level ``revision`` / ``hash`` dropped, floats snapped."""
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in ('revision', 'hash')}
    return snap_tree(obj)


def canonical(obj):
    """Canonical JSON text of a section (the string that is hashed)."""
    return json.dumps(canonical_tree(obj), sort_keys=True, separators=(',', ':'), default=str)


def section_hash(obj):
    """sha256 hex digest of :func:`canonical` (``section_hash`` / Flux ``digest``)."""
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


digest = section_hash          # Flux name


def ring_hash(iface):
    """``top_assembly.ring_hash`` as vco.interface.v1 defines it: section hash of the gnd_ring / vdd_ring records as
    written (Flux ``interface_v1.interface_ring_hash``; DS hashes the same two keys)."""
    top = (iface or {}).get('top_assembly') or {}
    return section_hash({'gnd_ring': top.get('gnd_ring'), 'vdd_ring': top.get('vdd_ring')})


def present_section_hashes(iface, names=SECTIONS):
    """{section: hash} of the dict-valued sections an interface carries (default top / active / passive /
    top_assembly)."""
    return {n: section_hash(iface[n]) for n in names if isinstance((iface or {}).get(n), dict)}


def normalize_shared(groups):
    """Canonical shared-ground declaration (Flux ``magconn.normalize_shared`` = DS ``interface_v1.normalize_shared``):
    None -> []; a list of lists of non-empty net names, each group deduplicated and sorted with at least two distinct
    names, groups sorted and deduplicated; anything else raises ValueError."""
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise ValueError('shared ground conductors must be a list of net-name lists')
    out = set()
    for group in groups:
        if not isinstance(group, list) or not all(isinstance(n, str) and n for n in group):
            raise ValueError('shared ground conductor group %r must be a list of net names' % (group,))
        names = tuple(sorted(set(group)))
        if len(names) < 2:
            raise ValueError('shared ground conductor group %r needs at least two distinct nets' % (group,))
        out.add(names)
    return [list(g) for g in sorted(out)]
