"""Passive magnet class, symbol and fit metadata from Flux and schematic packs."""
from . import fluxlink
from .passive_select import stock


def default_registry():
    """Use the configured Flux registry when available."""
    try:
        return fluxlink.library().registry
    except (fluxlink.FluxUnavailable, OSError):
        return None


def stock_structure(structure_key, magnet):
    family, variant = structure_key.split('/', 1)
    return stock(family, variant, magnet['name'], magnet.get('class'))['structure']


def structure_entry(reg, structure):
    for row in (reg or {}).get('structures') or []:
        if row.get('id') == structure:
            return row
    return None

def structure_class(reg, structure):
    """Class of a registered structure; None when the registry is absent or the structure unknown."""
    row = structure_entry(reg, structure)
    return row.get('class') if row else None

def symbol_shape(reg, structure):
    row = structure_entry(reg, structure)
    return row.get('symbol_shape') if row else None

def fit_structure(reg, structure):
    """(fmp structure, proxy) for a structure's schematic_fit view: its own model pack when the registry says it is
    available, else the first structure of the same class whose pack is (proxy True); the structure itself without a
    registry."""
    row = structure_entry(reg, structure)
    if row is None or (row.get('model_pack') or {}).get('status') == 'available':
        return structure, False
    for other in (reg or {}).get('structures') or []:
        if other.get('class') == row.get('class') and (other.get('model_pack') or {}).get('status') == 'available':
            return other['id'], True
    return structure, False
