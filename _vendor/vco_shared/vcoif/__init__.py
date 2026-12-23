"""vco.interface.v1 contract shared by DS, layout-gen, Flux, rc-annot and RCopt: hash rule, naming, pin modes,
split partition, EM freshness comparison and the JSON schema. Standard library only."""
import json
import os

from .hashing import (GRID, SCHEMA, SECTIONS, canonical, canonical_tree, digest, normalize_shared,  # noqa: F401
                      present_section_hashes, ring_hash, section_hash, snap, snap_tree)
from .naming import (ACTIVE_INST, ACTIVE_SUFFIX, FLAT, GROUND_PINS, GROUND_PORT, HIERARCHIES, PASSIVE_INST,  # noqa: F401
                     PASSIVE_SUFFIX, PGS_PIN, PORT_USES, SPLIT, SUPPLY, USE_ALIAS, SplitError, bit_of, bit_ports,
                     default_use_alias, feed_name, interface_shielded, is_magnetic, load_use_alias_data, magnet_role,
                     magnet_roles, merge_use_alias, mode_of, partition_magnet_terminals, pin_name, port_point,
                     shielded, split_packaged, use_of)
from .pinmode import (DEFAULT_PIN_MODE, PIN_MODES, box2, check_pin_mode, interface_pin_mode,  # noqa: F401
                      pin_mode_errors, point_errors)
from .emfresh import STATUSES, em_stale_sections, em_status, status_of  # noqa: F401
from . import schemacheck

_SCHEMA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', SCHEMA + '.schema.json')


def schema():
    """The vco.interface.v1 JSON schema (dict)."""
    with open(_SCHEMA_FILE, encoding='utf-8') as fh:
        return json.load(fh)


def validate(document):
    """JSON-schema errors of a complete interface document ([] = valid)."""
    return schemacheck.check(document, schema())
