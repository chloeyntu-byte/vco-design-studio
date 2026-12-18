"""File contract shared by DS, the external layout tool and Flux."""
import hashlib
import json
import subprocess
from functools import lru_cache

from .common import ROOT, read_json
from .schemacheck import validate as check_schema

SCHEMA = 'vco.interface.v1'
GRID = 0.005


@lru_cache(maxsize=1)
def schema():
    return read_json(ROOT / 'data' / 'schemas' / (SCHEMA + '.schema.json'))


def validate(document):
    """Return JSON schema errors for a complete interface."""
    return check_schema(document, schema())


def validate_schematic_fields(document):
    """Check the fields DS requires, including for older schematic-only receipts."""
    if not isinstance(document, dict) or document.get('schema') != SCHEMA:
        raise ValueError('Expected vco.interface.v1 for schematic split')
    for name, required in (('top', ('structure', 'cell')),
                           ('active', ('cell', 'instance', 'connection_points', 'legs', 'leg_gaps')),
                           ('passive', ('cell', 'instance', 'magnets'))):
        section = document.get(name)
        if not isinstance(section, dict) or any(key not in section for key in required):
            raise ValueError('Interface %s section requires %s' % (name, ', '.join(required)))


def _snapv(x):
    if isinstance(x, bool) or x is None:
        return x
    if isinstance(x, float):
        return round(round(x / GRID) * GRID, 3) + 0.0
    if isinstance(x, dict):
        return {k: _snapv(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_snapv(v) for v in x]
    return x

def canonical(obj):
    """Canonical JSON of a section (interface v1 hash rule): ``revision`` / ``hash`` dropped at the section level,
    every coordinate on the 0.005 um grid, sort_keys, compact separators."""
    if isinstance(obj, dict):
        obj = {k: v for k, v in obj.items() if k not in ('revision', 'hash')}
    return json.dumps(_snapv(obj), sort_keys=True, separators=(',', ':'), default=str)

def section_hash(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()

def em_stale_sections(iface, flux=None):
    """Names of what makes the EM result not current (contract §18). Empty list = current; None = no EM result.

    Always: 'assembly' / 'ring' (em.assembly_hash / em.ring_hash against the present passive.assembly_hash /
    top_assembly.ring_hash) and 'shared_ground' (the declared whitelist, passive.options, must be the solved one,
    passive.em_contract; a malformed declaration is never current).
    A record with ``em.em_dep_hash`` (Flux scheme b, api 1.14): only the EM dependency decides for active /
    top_assembly -- the present ``interface_v1.em_dependency_hash`` of the configured Flux (``flux_em_dependency``)
    against the record, and em.em_dep_version against Flux's EM_DEP_VERSION; a difference is 'em_dep'.
    em.interface_sections is reference only then (``em_report``). When the Flux cannot be loaded (or has no
    em_dependency_hash) the list holds 'flux_unavailable' (``em_status``: unknown, never current silently).
    A legacy record (no em_dep_hash): every section recorded in em.interface_sections whose present hash differs is
    named (the whole-section rule of api <= 1.13). ``flux``: a callable iface -> flux_em_dependency result (tests)."""
    em = (iface.get('passive') or {}).get('em')
    if not em:
        return None
    out = []
    if em.get('assembly_hash') != iface['passive'].get('assembly_hash'):
        out.append('assembly')
    if em.get('ring_hash') != (iface.get('top_assembly') or {}).get('ring_hash'):
        out.append('ring')
    if em.get('em_dep_hash'):
        dep = (flux or flux_em_dependency)(iface)
        if dep.get('status') != 'ok':
            out.append('flux_unavailable')
        elif dep['em_dep_hash'] != em['em_dep_hash'] or \
                (em.get('em_dep_version') is not None and em.get('em_dep_version') != dep.get('em_dep_version')):
            out.append('em_dep')
    else:
        for name, h in sorted((em.get('interface_sections') or {}).items()):
            sec = iface.get(name)
            if not isinstance(sec, dict) or h not in (sec.get('hash'), section_hash(sec)):
                out.append(name)
    # Compare the declared shared-ground groups against the solve contract.
    psec = iface['passive']
    try:
        declared = normalize_shared((psec.get('options') or {}).get('shared_ground_conductors'))
        solved = normalize_shared((psec.get('em_contract') or {}).get('shared_ground_conductors'))
        if declared != solved:
            out.append('shared_ground')
    except ValueError:
        out.append('shared_ground')
    return out

def _status_of_stale(st):
    if st is None:
        return 'missing'
    if not st:
        return 'current'
    return 'unknown' if st == ['flux_unavailable'] else 'stale'

def normalize_shared(groups):
    """Canonical shared-ground declaration, the same rule as Flux magconn.normalize_shared: None -> []; a list of
    lists of non-empty net names, each group deduplicated and sorted with at least two distinct names, groups sorted and
    deduplicated; anything else raises ValueError."""
    if groups is None:
        return []
    if not isinstance(groups, list):
        raise ValueError('shared ground conductors must be a list of net-name lists')
    out = set()
    for g in groups:
        if not isinstance(g, list) or not all(isinstance(n, str) and n for n in g):
            raise ValueError('shared ground conductor group %r must be a list of net names' % (g,))
        names = tuple(sorted(set(g)))
        if len(names) < 2:
            raise ValueError('shared ground conductor group %r needs at least two distinct nets' % (g,))
        out.add(names)
    return [list(g) for g in sorted(out)]

def em_status(iface, flux=None):
    """missing / stale / current / unknown of the EM result (contract §18; ``em_stale_sections`` names the reasons).
    current: em.assembly_hash and em.ring_hash equal the present ones, the shared-ground declaration is the solved
    one, and -- record with em_dep_hash -- the present EM dependency hash (configured Flux) equals it, or -- legacy
    record -- every em.interface_sections hash equals its present section. Unknown: the record has em_dep_hash but
    the configured Flux could not compute the present one and nothing else is stale (callers must not treat it as
    current). Any definite reason (assembly / ring / em_dep / a legacy section / shared_ground) is stale."""
    return _status_of_stale(em_stale_sections(iface, flux=flux))



def flux_em_dependency(interface):
    """Ask the configured Flux for the current EM dependency identity."""
    from . import fluxlink

    folder = fluxlink.discover()['path']
    if folder:
        try:
            result = fluxlink.call(folder, ['em_dependency'], {'interface': interface})['em_dependency']
        except (OSError, ValueError, subprocess.SubprocessError, fluxlink.FluxUnavailable):
            result = None
        if isinstance(result, dict) and result.get('em_dep_hash'):
            return dict(result, status='ok')
    return {'status': 'unavailable'}
