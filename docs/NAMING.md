# Naming and split ports

Use naming v2 for the Active_TOP / Passive_TOP split. The two cells are TOP_ACTIVE and TOP_PASSIVE in the native
library. Each top instance connects the contact ports recorded in the split interface. Contacts preserve the parent net
and identify their side and device. A magnet with a shield or ground ring has a ground terminal. The split carries its
shared return on PGS_GND. The native names table records physical names, aliases and measurement points.

## Register control words

TOP (flat or split), Active_TOP, CT_MAIN, CT_AUX, and the tail arrays each expose one terminal per control word
they carry. Schematic and symbol terminals use the same name, for example `MAIN<3:0>`, `AUX<2:0>`, or
`TAIL<2:0>`. A single-bit word uses `MAIN<0>` (or the corresponding AUX or TAIL member). Bit 0 is the LSB.
Control-word connections between blocks use bus wires. Inside an array, taps connect individual units to named
members such as `MAIN<0>`. A unit's local switch terminal remains `SW`.

| DS Spectre deck and electrical graph | Native netlist and source CDL | OA schematic and symbol port |
| --- | --- | --- |
| `MAIN_Bk` (v1: `main_Bk`) | `MAIN<k>` | `MAIN<n:0>` |
| `AUX_Bk` (v1: `aux_Bk`) | `AUX<k>` | `AUX<m:0>` |
| `TAIL_Bk` (v1: `tail_Bk`) | `TAIL<k>` | `TAIL<j:0>` |
| Array-local `Bk` | Corresponding `MAIN<k>`, `AUX<k>`, or `TAIL<k>` | Same word as at the parent level |

The Studio keeps the existing scalar spelling in its own `circuit.scs` and `tb.scs` so older projects, code drives,
node references and graph identities keep working. Named members match bit for bit. Source CDL and native auCDL
use expanded member names in each cell. Native Spectre comparison reads the member names, including escaped
angle brackets. The names table lists the per-cell mappings in `control_bit_aliases`; the empty key represents
TOP. Its cell `ports` and net rows use the expanded electrical names, and cell `oa_ports` lists the physical
terminals.

Schematic pins sit in separate columns. Circuit wires carry a same-name label for each connected pin, including
supplies. A top-level port that no device uses is removed from the cell: the bias input VDC exists only for a
structure whose devices use it (a tail or top current source, a gate bias). Class-B NMOS, Murphy, Lim, Du and Hegazi
voltage have no VDC pin in the symbol, netlist, OA view or TB request, and the Studio's own `tb.scs` has no bias
source for them.
The same drawing rules apply to Circuit graph.
