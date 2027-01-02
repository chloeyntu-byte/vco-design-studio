# Interfaces for the external layout tool, Layout RCopt and Flux

VCO Design Studio exports the TOP, Active_TOP and Passive_TOP schematics and exchanges files with the external
layout tool. The other tool owns physical layout, technology rules, GDS and physical verification.

## Recommended order

For a physical split design, run the tools in this order (each step reads the files the previous ones wrote):

1. layout-gen `plan` (Active and ring plan, `interface.json`);
2. Flux (Passive_TOP assembly and EM, from the plan's interface);
3. layout-gen `ring --passive-gds` (the Flux Passive merged; final `interface.json`, LVS);
4. Design Studio `launch native export ... --interface <interface.json> --execute` (TOP / Active_TOP / Passive_TOP
   schematics, `active-cells.json`);
5. rc-annot (`pex`, then `oa-import` of the extracted Active views);
6. Design Studio `launch native netlist-post` (config_post netlist).

## Design Studio to the layout tool and Layout RCopt

`vco.run.profile.v1` points to the generated directory and records its block, design id, graph hash, technology, structure and
layout variant, requested cell, the Studio's own revision, frequency band, EM intent and run root. The directory contains
`project.json`, `manifest.json`, `graph.json` and `binding.json`. Keep the graph and binding with the profile.
The [profile schema](../data/schemas/vco.run.profile.v1.schema.json) defines the complete record.

    ./launch to-layout --design example-design --profile-out profile.json --no-emx
    ./launch gui --profile profile.json --page handoff

Use **Save layout profile** in the Design hand-off page to write the same file. The run root is also stored relative
to the profile when it is under the profile directory. `--layout-variant` forwards an external variant, including
layout-only variants, and `--interface` records an existing interface. A null `layout.template` delegates template
selection to the external tool. An externally registered pack can supply a logical `pack:` template reference.
Two checks of the layout flow are on unless they are switched off, in the page and on the command line alike: DRC (`layout.drc`,
`--no-drc`) and, for a design with magnets, the capacitance between the coil legs and the devices under them
(`layout.leg_caps`, `--no-leg-caps`). `partitions` lists what is drawn: for a VCO one entry with `chain` `split` (Active_TOP and
Passive_TOP of one cell) and the roles of its magnets. `design.smoke_plan` names `smoke-plan.json` beside the profile, the
cheapest measurement plan that tells whether a netlist of the design works ([Measuring](MEASURE.md)); its results are no
acceptance data. Beside a profile with another name it is `<stem>.smoke-plan.json`. When that file exists with other contents,
nothing is written and the command ends with exit code 2. Other layout templates than the
structure's own are chosen in Layout RCopt: Flow > **Layout inputs…**.
The rest of the profile holds design facts only. Other run policy (`layout.hierarchy`, `run.name`) and the other
tools' locations and pinned revisions (`tools.flux`, `tools.rcannot`, `tools.layout_gen`, ...) are added by Layout
RCopt (`lrcopt profile new --from-ds`); the Studio no longer reads the external layout tool's configuration.

Open the profile in the Layout RCopt Flow page, or configure `tools.lrcopt.root` and add `--launch` to open
it from the command line. `--no-emx` sets `passive.emx` to `none` for geometry-only work. The freeze state of a profile
comes from the freeze or delivery record above the design that names its design id, also after the task was copied or moved.
The frequency band comes from the task folder (`task.json`): the range in the freeze record of the design, else the band of
the task specification; without a task from a `spec.json` in the design folder or the one above. The band in a delivery record
is not read: a design that has only that record gets a profile without a band. A magnetic selection is forwarded in
`passive.selection` and `passive.switch` for the external tool to apply.

## Packaged graph and source CDL for the layout tool

The layout tool reads the packaged hierarchy from a file instead of importing the Studio's packaging code.
`launch generate` writes `packaged.json` into every generated directory and lists it in `manifest.json` `files`;
`manifest.json` `packaged` names the file, or holds `{"error": ...}` when the design could not be packaged (the design
is still generated). `launch to-layout` and **Save layout profile** write a fresh copy beside the profile for the
requested cell and interface and record it in the profile as `design.packaged` (`path`, `sha256`, `split`,
`interface`), or `{"error": ...}` as a hand-off warning. `launch schematic packaged <generated_dir> --out F
[--cell C] [--interface I]` writes it for an existing directory.

The file uses schema `ds.packaged.v1` ([schema](../data/schemas/ds.packaged.v1.schema.json)):

| Field | Content |
|---|---|
| `schema`, `producer` | `ds.packaged.v1`; `{"tool": "ds", "version"}` |
| `block`, `family`, `variant`, `naming`, `graph_hash` | the design and its manifest `graph_hash`; `block` is `vco` |
| `cell` | top cell the names use; CDL cells are `<cell>_<subcircuit>` |
| `packaged` | packaged graph in the design naming: `name`, `ports`, `parameters`, `instances` (`name`, `role`, `master`, `nodes`, `parameters`), `subcircuits` |
| `modules`, `names`, `equivalent` | schematic module table (`name`, `cell`, `kind`, `members`, `ports`, `port_order`), names table ([Naming](NAMING.md)) and the packaging equivalence verdict |
| `control_ports`, `control_bit_aliases` | OA control port to MSB-first members, and Studio control net to OA/CDL member name (see "Control ports") |
| `split` | `status` `ok`, `unsupported` (structure without a split) or `error` with `reason`. With `ok`: `source` (`logical` or `interface`), `packaged` (TOP = `Active_TOP` + `Passive_TOP`), `names`, `cells` (subcircuit to CDL cell), `active_ports`, `passive_ports`, `contacts` (connection point to `[net, device.terminal]`), `outputs`, `feeds`, `joined` (`[magnet, terminal, net]` of nets that only magnet terminals share, of one magnet or several: metal inside Passive_TOP without a pin; absent when there is none), `magnet_dots` (the dotted terminals: per magnet with two coupled windings `k` > 0 and two `windings` of `dot`, `end` and their nets `dot_net`, `end_net`; currents into the dotted terminals add their flux. Terminals are those of `modules[].ports`; the windings are P1-P2 and S1-S2 of a transformer, the halves P-CT and CT-N of a tapped coil. A layout or EM model whose coupling has the other sign is connected the wrong way round), `port_points`, `control_ports` of Active_TOP, `native_nets` (below) |
| `device_bindings` | the PDK devices. `roles`: device role to device cell, by the role the instances carry (`binding_role`, else `role`) and by the project's `switch_device` word, so `roles[slots[].params.switch_device]` is the cell of the array switch. `used`: by device cell, its `model`, `cell` and `count` with the multiplicity of the cells |
| `electrical`, `slots` | circuit facts and replaceable parts of the design ("Electrical facts and slots" below) |
| `views.v1` | naming v2 designs only: the same design packaged under its naming v1 names (`packaged`, `modules`, `names`, `equivalent`) |

The split view without an interface is the logical split: every magnet counts as shielded, so Passive_TOP has
`PGS_GND`. With an interface, its magnet roles and shield switches apply. The file is not part of any design
identity.

`split.packaged` and `split.names` describe the LVS source, where a winding of Passive_TOP sits on its logical net, for
example `SN`, next to the contact nets `SN__GM` and `SN__AUX` of the Passive pins. The native schematic has no net
`SN` there: each winding leg is on one contact net and ideal shorts join the others to it. `split.native_nets` gives
the native name of every such net, `{"Passive_TOP": {"SN": ["SN__GM"]}}`; a net that is not listed keeps its name.
Two legs on one net can give two names; a centre tap without a pin has none (`[]`). The choice follows the interface when one is given, so read the file written
with the same interface as the export. It is `null`, with `native_nets_reason`, when the native export would refuse
that interface.

### Electrical facts and slots

`electrical` states what the circuit is, so that no other tool has to declare it again. It comes from the topology's
`electrical` section ([Structure packs](PACKS.md)) with every default filled in, nets in the design's naming:

| Field | Content |
|---|---|
| `output_dc` | DC level of the outputs: `vdd`, `half_vdd` or `vdc` |
| `ic_rule` | start-up kick, `{node: [reference level, sign]}`; empty for the differential kick on the outputs |
| `cm_modes` | common-mode modes: `name`, `nodes` (`{node: weight}`), `ref`, `role`. `design`: a network of the structure is tuned to 2 f0 in this mode; `reported`: only observed |
| `winding_scales` | project parameter to the magnet elements it scales |
| `power_knob` | the parameter that sets the current, and the sign of its effect |
| `tail_r` | attach point of the switched tail-resistor array, `refused` with the reason, or null |
| `bias` | `form` (`current_source`, `gate_voltage`, `self_biased`), the bias `net` and the modules it drives; derived from the graph |
| `supplies` | role of each source that drives the design: `VDD` `core`, `VDDB` `array_logic` (separate supply of the array drivers), `VDC` `bias`, `REG_<register>` `register_bit`. The testbench request names the same sources |
| `ground` | the reference net |
| `pairs` | differential net pairs `{p, n}`: the circuit's own nets with the outputs first, then the nets inside the modules under their full names (`CT_MAIN/IB0/BOT_P`, both plates of every bit), then the contact nets of the split view in the same places (`OUTP__GM` / `OUTN__GM`). They follow from the symmetry of the circuit, not from names; device values do not count. Centre taps, control nets and the inside of a magnet are not listed. The list is complete: a net that is not in it has no counterpart |

The rows of `modules` also carry `dc_ports` (ports through which the operating current flows; the balanced legs of a
pair count only when they carry it), `use` (the connection-point use in `<net>__<use>`; the bits of an array have their
own points `B<k>` or `<use>_B<k>`), `magnet_role` (`main` tank magnet or `tail`, which includes a head magnet) and, for arrays, their `register`. Top
instances that the schematic packaging does not wrap are listed after the others with `wrapper: false`: capacitor
banks (`bank`), tail-resistor arrays (`resistor_array`), single current sources (`bias`), fixed capacitors
(`fixed_cap`), DECAP (`decap`) and a resistor between two taps of the magnets (`res_tap`). A primitive has `cell` null.
Every row also has `role`, the word of `vco_shared.roles` `part_role` (`gm`, `bank`, `aux_bank`, `tail_r`, `bias`, `fixed_cap`,
`decap`, `res_tap`, `tank_inductor`, `tail_inductor`), and `removable`.

`module_options` lists the modules of the structure that can be taken out or added, present or not
([Optional modules](SCHEMATIC.md#optional-modules)): `name`, `role`, `state` and `default` (`on`, `off`), `can` (`remove`, `add`),
`nets` (`{port: net}` it connects to), `removed` (`open`: its nets stay as they are, or `{net: where it goes}`) and `with`
(modules that go together).

`tail_arrays` is there only when the design has a tail-resistor array, one entry per side:

| Field | Content |
|---|---|
| `module`, `cell`, `side` | its row in `modules`, its cell, `n` or `p` |
| `connection`, `encoding` | `parallel` or `series`; `binary` or `thermometer` |
| `bits[]` | `bit`, `weight`, `pin` of the cell, `control` (top-level control net), and its instances: `resistors`, `switches`, `drivers` |
| `source_net`, `rail`, `driver_supply`, `source_terminals` | the net at the core sources, the rail, the supply of the switch drivers, the core terminals on the source net |
| `control_one`, `max_code` | what a control bit at 1 does; the highest usable code |
| `codes[]` | `code`, `control` (bit values, LSB first), `r_target_ohm`, `r_device_ohm` (the resistors as drawn), `r_total_ohm` (with the switches; no wiring) |
| `r_total_at` | conditions of `r_total_ohm`: TT, 27 °C, full gate drive, from the binding's `switch_ron_ohm_um`. Null, with `r_total_ohm` null, when the binding states no figure |

`slots` lists the parts that can be replaced as a unit:

| Field | Content |
|---|---|
| `slot`, `role` | name (`main`, `aux`, `tail_r`, or the magnet instance) and role (`bank`, `aux_bank`, `tail_r`, `tank_inductor`, `tail_inductor`) |
| `interface` | `<role>@<version>` |
| `impl` | `<role>.<name>`, for example `bank.binary` or `tail_r.thermometer`; null when the slot is off, which is listed with its attach point |
| `params` | the project options in force; `knobs` names the project parameter of each role with its legal range (a lower limit of 0 is exclusive, null is open) |
| `registers` | `name`, `bits`, `encoding` (`binary`, `thermometer`), `polarity`: what code 0 does (`zero_all_on`, `zero_all_off`) |
| `modules`, `nets` | rows of `modules`, and the nets the part connects to |

A magnet slot names the passive structure and its topology options (leg layout, shield, ring; null = default), never
dimensions; `selected` is false while the project keeps the stock structure, and the name is `template` when no stock
structure is known. The words are those of `vco_shared.roles`; `roles.check(document)` lists problems. Tools compare
their own tables with these fields first; none of them changes a design identity.

The LVS source of the same split comes from

    ./launch schematic cdl example-design --out source.cdl --hierarchy split --cell VCO

`--hierarchy split` writes `<cell>` with the `Active_TOP` and `Passive_TOP` instances, `<cell>_ACTIVE` with one port
per connection point and the control words expanded to `MAIN<k>`, and `<cell>_PASSIVE` as a black box; `flat` writes
the design hierarchy. Without the option the design's own hierarchy applies. A `vco.interface.v1` given to
`--decap-from` also supplies the magnet roles and shields of the split.

## External layout tool to Design Studio

Supply a [`vco.interface.v1` document](../data/schemas/vco.interface.v1.schema.json) for the exported graph and
target cell. Its `top` declares the top cell and family/variant. `active` declares the Active_TOP instance, its
connection points, leg limits and optional DECAP. `passive` declares the Passive_TOP instance, magnets, port order,
ground pins and any frozen EM result. `top_assembly` carries the top-level connection points and ring identity.
Coordinates use the TOP frame in micrometres. Preserve the named contacts, ordered ports, section revisions and
hashes across hand-offs. Hashes use canonical JSON with top-level `revision` and `hash` omitted and floats
snapped to the interface grid. Supply `versions.graph_hash` from the generated design.

The hash rule, the split naming (`split_packaged`, connection-point pin names) and the schema are those of the
vendored **vco-shared** (`_vendor/vco_shared`, the `vcoif` package), so DS, the layout tool and Flux compute
bit-identical hashes and names. cds.lib files are read with its `cdslib` rules (measured on Virtuoso IC 6.1.8) and
Passive Touchstone passivity uses its `touchstone.passivity` rule: passive when `min eig(I - S^H S) >= -1e-6` at
every sample; a model that misses this but keeps `sigma_max <= 1 + 1e-6` is used with a warning, a larger
violation is refused. See README "Vendored libraries".

    ./launch native export example-design --hierarchy split --interface interface.json \
        --library Demo --cell VCO --workspace . --output native-out

The exporter checks the structure, target cell, generated graph identity, Active identity and schematic contacts.
With neither an explicit nor neighboring interface, `--hierarchy split` prepares a logical split. Use `--no-layout`
to select logical split even when the generated directory contains an interface. See [Native export](NATIVE.md).

- `--snp` supplies a Passive Touchstone file in the interface's port order. DS freezes the reduced pre-simulation model using the retained leg-end ports and shorting the other taps.
- `--segmented-fit` supplies an external segmented model. `--flux-interface` checks the Active identity used by Flux.
- `--decap-from` takes an interface or an existing DECAP receipt. The DECAP settings must agree when both are supplied.
- `native netlist-post` takes the interface and a verified split export receipt. It preserves the extracted Active view and checks the frozen Passive model before netlisting. `postcal` accepts the resulting Spectre deck.

## Active cells and the extracted Active view

A split native export with an auCdl netlist writes `active-cells.json` beside `native-receipt.json`, which names it in
`active_cells`. The extraction tool reads it to extract Active_TOP and its modules
([schema](../data/schemas/ds.active_cells.v1.schema.json), `ds.active_cells.v1`):

| Field | Content |
|---|---|
| `schema` | `ds.active_cells.v1` (absent in files written before the field existed) |
| `lib` | target OA library |
| `top` | the Active_TOP cell, `<cell>_ACTIVE` |
| `modules` | one entry per cell of the Active hierarchy, Active_TOP first: `cell`, `scope` (`active_top` or `module`) and `cdl`, the absolute path of a complete native CDL of that cell and every cell under it (`active-cdl/<cell>.cdl`) |
| `hcells` | the module cells, sorted |
| `cdl` | the Active_TOP scope CDL (`modules[0].cdl`) |
| `sim_subckt` | the subcircuit name the post-layout netlist uses for Active_TOP |

`native netlist-post` needs the extracted Active view: the extraction tool writes view `av_extracted` of the
Active_TOP cell into the export's target library (`<library>/<cell>_ACTIVE/av_extracted`). The export's
`config_post` binds Active_TOP to that view; until it exists the receipt reports it as pending, and netlist-post is
blocked with that reason.

### The post-layout netlist as a device under test

`native netlist-post` writes into a new folder: `status.json`, `netlist-post.json` (its result, also printed), the
netlister's run in `netlist-worker/`, and `post_netlist/`, which a testbench uses in place of the generated
`circuit.scs`:

| File | Content |
|---|---|
| `dut.scs` | subcircuit definitions only (no model include, options or global parameters). The last one has the name and the ports, in their order, of the design's `graph.json`. The S-parameter model of the Passive is named without a folder; Spectre finds it beside `dut.scs` when the file is included. A program that copies the text elsewhere calls `kernel.postpack.absolute_files(text, folder)` |
| `<name>.sNp` | the Touchstone file the netlist uses, for an export with `--snp` |
| `post.json` | `vco.post_netlist.v1`: `layout_id` (the hash over `dut.scs` and the Touchstone files, also the hash of the package in `artifacts.json`), `dut` (file, sha256, subcircuit, ports, internal nets), `design` (`design_id` = `physical_identity` of the generated folder, graph hash, structure, PDK), `nport` (file, sha256, port order, reference), `models` (files and sections the netlist needs), `pvt.process` (the same files with the sections of each process corner they have; `corners_missing` gives the reason for the others), `parameters_written` (design parameters a cell used, written with their value), `em_status`, `extraction`; with `--leg-caps` also `leg_caps` |

`artifacts.json` (`ic.artifacts.v1`) of the output folder lists the package for another program, with a hash over
`dut.scs` and the Touchstone files: the same extraction and EM result give the same hash in any folder. It is written
last, also for a failed run. `launch native export` writes one for its receipt and its Active cells, `launch to-layout`
one beside the profile.

`--extraction extract_list.json` records the extraction in `post.json` (tool, fingerprint, parasitic `corner` with
`name`, `source` and `rules_sha256`; null when the list does not state it, which means unknown). When the package cannot be written, the netlist is still given and
`package.status` is `failed` with the reason.

`--leg-caps leg_over_active.json` (`vco.layout.leg_over_active.v1` of the layout generator) adds the capacitance between the
coil legs and the Active metal under them, which neither the extraction nor the EM model holds. `by_contact` becomes one capacitor
`CLEG_<n>` per entry in the extracted Active cell, from the contact (`OUTP__B0`) to the net it names; `ground` goes to `VSS` and
may be negative, since it corrects the leg-to-substrate capacitance of the EM model. The other totals of the file are not used. The
file is refused when its `identity` (`active_geometry_hash`, or `active_hash` when that is missing, and `magnet_geometry_hash`) is not that
of `--interface`, and when a contact or a net is not in the cell; all of those are named. `post.json` then has `leg_caps`: file, sha256, number of
capacitors and contacts, total, the identity compared; `measure run --post` keeps it in the manifest of the results. Without the option every
output is as before.

## Design Studio to Flux

A per-magnet hand-off uses `ds.flux_handoff.v1` and carries no geometry: the structure, its PGS / GND ring and tap
switches, the port layout (leg side), port roles, work library, technology id and EM frequency hint. Its
`ds_handoff.geometry` is `none`, the value Flux reads as a hand-off without geometry. Sizes are set in Flux. See
[Passive models](PASSIVE.md).

## Control ports

The external TOP and Active_TOP schematic and symbol interfaces use one OA port per register word they carry,
such as `MAIN<3:0>`. Source CDL and native netlists expand that port to `MAIN<3>` through `MAIN<0>`. The RCopt
profile records the member order in `design.control_ports` and the Studio Spectre-to-CDL name mapping in
`design.control_bit_aliases`. See [Naming](NAMING.md) for the array-local names and single-bit form.

Flux connection points describe winding contacts, feeds, outputs and the shield return. Register words connect at
the schematic TOP and Active_TOP boundary. The Flux magnetic port order still follows the physical connection
points.
