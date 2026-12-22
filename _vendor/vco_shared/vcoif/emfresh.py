"""EM freshness of an interface's Passive EM record: the comparison only.

Flux is the only authority on whether an EM result is current (it alone knows what the assembly read: em_dep,
solver fingerprints, numerics selection). This module holds the part every reader shares -- comparing recorded
hashes with present ones -- and takes the Flux side from the caller:

* ``em_dependency(iface) -> {'status': 'ok', 'em_dep_hash': ..., 'em_dep_version': ...}`` (anything else = Flux
  unavailable). DS / layout-gen obtain it by running ``flux em_dependency`` as a subprocess.
* ``authority(iface) -> 'missing'|'stale'|'current'`` (Flux ``interface_v1.em_status``). When given, its answer is
  returned as is: the shared comparison is then only a pre-check (``em_stale_sections``) for reports.

Without ``authority`` the result is the DS rule (public DS ``interface_v1.em_status``), with one change: the ring is
compared with the ring hash recomputed from ``top_assembly`` (:func:`hashing.ring_hash`, the Flux rule) rather than
with the stored ``top_assembly.ring_hash`` field (identical whenever the writer kept the field current).
"""
from .hashing import normalize_shared, ring_hash, section_hash

STATUSES = ('missing', 'stale', 'current', 'unknown')


def em_stale_sections(iface, em_dependency=None):
    """Reasons the EM result is not current: [] = current, None = no EM record.

    'assembly' / 'ring' (em.assembly_hash / em.ring_hash vs the present ones), 'em_dep' (record with em_dep_hash:
    the injected Flux dependency differs, hash or em_dep_version), 'flux_unavailable' (record with em_dep_hash and
    no usable ``em_dependency``), a section name (legacy record without em_dep_hash: em.interface_sections entry
    that differs from the present section), 'shared_ground' (declared passive.options.shared_ground_conductors
    differ from the solved passive.em_contract ones, or either is malformed)."""
    passive = (iface or {}).get('passive') or {}
    em = passive.get('em')
    if not em:
        return None
    out = []
    if em.get('assembly_hash') != passive.get('assembly_hash'):
        out.append('assembly')
    if em.get('ring_hash') != ring_hash(iface):
        out.append('ring')
    if em.get('em_dep_hash'):
        dep = em_dependency(iface) if em_dependency is not None else None
        if not isinstance(dep, dict) or dep.get('status') != 'ok' or not dep.get('em_dep_hash'):
            out.append('flux_unavailable')
        elif dep['em_dep_hash'] != em['em_dep_hash'] or \
                (em.get('em_dep_version') is not None and em.get('em_dep_version') != dep.get('em_dep_version')):
            out.append('em_dep')
    else:
        for name, h in sorted((em.get('interface_sections') or {}).items()):
            sec = iface.get(name)
            if not isinstance(sec, dict) or h not in (sec.get('hash'), section_hash(sec)):
                out.append(name)
    try:
        declared = normalize_shared((passive.get('options') or {}).get('shared_ground_conductors'))
        solved = normalize_shared((passive.get('em_contract') or {}).get('shared_ground_conductors'))
        if declared != solved:
            out.append('shared_ground')
    except ValueError:
        out.append('shared_ground')
    return out


def status_of(reasons):
    """missing / current / unknown / stale of an :func:`em_stale_sections` result."""
    if reasons is None:
        return 'missing'
    if not reasons:
        return 'current'
    return 'unknown' if reasons == ['flux_unavailable'] else 'stale'


def em_status(iface, em_dependency=None, authority=None):
    """'missing' / 'stale' / 'current' / 'unknown'. With ``authority`` (Flux em_status) its verdict decides;
    'unknown' must never be treated as current."""
    if authority is not None:
        verdict = authority(iface)
        if verdict not in STATUSES:
            raise ValueError('EM authority returned %r, expected one of %s' % (verdict, ', '.join(STATUSES)))
        return verdict
    return status_of(em_stale_sections(iface, em_dependency))
