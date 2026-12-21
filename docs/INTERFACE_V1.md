# Interfaces for the external layout tool, Layout RCopt and Flux

VCO Design Studio exports the TOP, Active_TOP and Passive_TOP schematics and exchanges files with the external
layout tool. The other tool owns physical layout, technology rules, GDS and physical verification.

## Design Studio to the layout tool and Layout RCopt

`vco.run.profile.v1` points to the generated directory and records its graph hash, technology, structure and
layout variant, requested cell, tool revisions, frequency band, EM intent and run root. The directory contains
`project.json`, `manifest.json`, `graph.json` and `binding.json`. Keep the graph and binding with the profile.
The [profile schema](../data/schemas/vco.run.profile.v1.schema.json) defines the complete record.

    ./launch to-layout --design example-design --profile-out profile.json --no-launch --no-emx
    ./launch gui --profile profile.json --page handoff

Use **Save layout profile** in the Design hand-off page to write the same file. The run root is also stored relative
to the profile when it is under the profile directory. `--layout-variant` forwards an external variant, including
layout-only variants, and `--interface` records an existing interface. A null `layout.template` delegates template
selection to the external tool. An externally registered pack can supply a logical `pack:` template reference.
When configured through `tools.layout_gen.root`, the external tool has its own provenance entry.

Open the profile in the Layout RCopt Flow page, or configure `tools.lrcopt.root` and omit `--no-launch` to open
it from the command line. `--no-emx` sets `passive.emx` to `none` for geometry-only work. Profiles draw their
frequency and freeze information from the available design evidence. A magnetic selection is forwarded in
`passive.selection` and `passive.switch` for the external tool to apply.

## External layout tool to Design Studio

Supply a [`vco.interface.v1` document](../data/schemas/vco.interface.v1.schema.json) for the exported graph and
target cell. Its `top` declares the top cell and family/variant. `active` declares the Active_TOP instance, its
connection points, leg limits and optional DECAP. `passive` declares the Passive_TOP instance, magnets, port order,
ground pins and any frozen EM result. `top_assembly` carries the top-level connection points and ring identity.
Coordinates use the TOP frame in micrometres. Preserve the named contacts, ordered ports, section revisions and
hashes across hand-offs. Hashes use canonical JSON with top-level `revision` and `hash` omitted and floats
snapped to the interface grid. Supply `versions.graph_hash` from the generated design.

    ./launch native export example-design --hierarchy split --interface interface.json \
        --library Demo --cell VCO --workspace . --output native-out

The exporter checks the structure, target cell, generated graph identity, Active identity and schematic contacts.
With neither an explicit nor neighboring interface, `--hierarchy split` prepares a logical split. Use `--no-layout`
to select logical split even when the generated directory contains an interface. See [Native export](NATIVE.md).

- `--snp` supplies a Passive Touchstone file in the interface's port order. DS freezes the reduced pre-simulation model using the retained leg-end ports and shorting the other taps.
- `--segmented-fit` supplies an external segmented model. `--flux-interface` checks the Active identity used by Flux.
- `--decap-from` takes an interface or an existing DECAP receipt. The DECAP settings must agree when both are supplied.
- `native netlist-post` takes the interface and a verified split export receipt. It preserves the extracted Active view and checks the frozen Passive model before netlisting. `postcal` accepts the resulting Spectre deck.

## Design Studio to Flux

A per-magnet hand-off uses `ds.flux_handoff.v1` and carries no geometry: the structure, its PGS / GND ring and tap
switches, the port layout (leg side), port roles, work library, technology id and EM frequency hint. Sizes are set in
Flux. See [Passive models](PASSIVE.md).

## Control ports

The external TOP and Active_TOP schematic and symbol interfaces use one OA port per register word they carry,
such as `MAIN<3:0>`. Source CDL and native netlists expand that port to `MAIN<3>` through `MAIN<0>`. The RCopt
profile records the member order in `design.control_ports` and the Studio Spectre-to-CDL name mapping in
`design.control_bit_aliases`. See [Naming](NAMING.md) for the array-local names and single-bit form.

Flux connection points describe winding contacts, feeds, outputs and the shield return. Register words connect at
the schematic TOP and Active_TOP boundary. The Flux magnetic port order still follows the physical connection
points.
