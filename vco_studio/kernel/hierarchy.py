"""Hierarchy selection and the split (Active_TOP / Passive_TOP) naming rules (NAMING.md section 12).

The rules are the vendored vco-shared ``vcoif`` (vco_studio/kernel/vendored.py), shared bit for bit with the layout tool,
Flux and the other readers of vco.interface.v1; this module only re-exports them under DS's names. The interface
hash rule lives in :mod:`vco_studio.kernel.interface_v1` (there is deliberately no ``section_hash`` / ``canonical`` here).
"""
from .vendored import vcoif

FLAT, SPLIT, HIERARCHIES = vcoif.FLAT, vcoif.SPLIT, vcoif.HIERARCHIES
GROUND_PORT = vcoif.GROUND_PORT          # magnetic port revision 2: a shielded magnet cell's ground terminal
PGS_PIN = vcoif.PGS_PIN
ACTIVE_INST, PASSIVE_INST = vcoif.ACTIVE_INST, vcoif.PASSIVE_INST
ACTIVE_SUFFIX, PASSIVE_SUFFIX = vcoif.ACTIVE_SUFFIX, vcoif.PASSIVE_SUFFIX
SUPPLY = vcoif.SUPPLY
PORT_USES = vcoif.PORT_USES
USE_ALIAS = vcoif.USE_ALIAS              # core + known packs (data/use_alias.json of the vendored copy)
SplitError = vcoif.SplitError

mode_of = vcoif.mode_of
shielded = vcoif.shielded
bit_of = vcoif.bit_of
magnet_role = vcoif.magnet_role
interface_shielded = vcoif.interface_shielded
bit_ports = vcoif.bit_ports
use_of = vcoif.use_of
pin_name = vcoif.pin_name
feed_name = vcoif.feed_name
port_point = vcoif.port_point
partition_magnet_terminals = vcoif.partition_magnet_terminals
split_packaged = vcoif.split_packaged
magnet_roles = vcoif.magnet_roles
