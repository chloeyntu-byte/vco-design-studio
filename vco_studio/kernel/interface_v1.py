"""File contract shared by DS, the external layout tool and Flux.

The hash rule (canonical JSON, 0.005 um grid snapping, section hash), the shared-ground normalisation and the JSON
schema are the vendored vco-shared ``vcoif`` (vco_studio/kernel/vendored.py); this module adds DS's own checks and the EM
freshness comparison against the configured Flux."""
import subprocess

from .vendored import vcoif

SCHEMA = vcoif.SCHEMA
GRID = vcoif.GRID
schema = vcoif.schema
canonical = vcoif.canonical
section_hash = vcoif.section_hash
normalize_shared = vcoif.normalize_shared
status_of = vcoif.status_of


def validate(document):
    """Return JSON schema errors for a complete interface."""
    return vcoif.validate(document)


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

def em_status(iface, flux=None):
    """missing / stale / current / unknown of the EM result (contract §18; ``em_stale_sections`` names the reasons).
    current: em.assembly_hash and em.ring_hash equal the present ones, the shared-ground declaration is the solved
    one, and -- record with em_dep_hash -- the present EM dependency hash (configured Flux) equals it, or -- legacy
    record -- every em.interface_sections hash equals its present section. Unknown: the record has em_dep_hash but
    the configured Flux could not compute the present one and nothing else is stale (callers must not treat it as
    current). Any definite reason (assembly / ring / em_dep / a legacy section / shared_ground) is stale."""
    return status_of(em_stale_sections(iface, flux=flux))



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
