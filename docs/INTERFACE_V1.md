# Layout and Flux hand-off interfaces

Studio writes a vco.run.profile.v1 document with the generated directory and graph hash, structure and layout variant,
optional vco.interface.v1, tool revisions, source of the frequency band and EM intent. The JSON schema is in
[data/schemas](../data/schemas). Paths are resolved before writing. The run root is recorded relative to the profile
when it is under the profile directory as well as by its absolute path.

    ./launch to-layout --design example-design --profile-out profile.json --no-launch --no-emx
    ./launch gui --profile profile.json --page handoff

The Designer can save the same profile in Design hand-off. Layout RCopt reads it on its Flow page. The CLI opens the
configured RCopt executable unless --no-launch is selected. Set passive.emx to none through --no-emx for geometry-only
work. A generated design has a freeze section with its evidence qualification. Missing evidence stays unknown.

A per-magnet hand-off uses ds.flux_handoff.v1. It carries the realized magnetic design, technology identity,
work library, leg lengths, expected port roles and an EM frequency hint. See [Passive models](PASSIVE.md).

## Control ports

The external TOP and Active_TOP schematic and symbol interfaces use one OA port per register word they carry,
such as `MAIN<3:0>`. Source CDL and native netlists expand that port to `MAIN<3>` through `MAIN<0>`. The RCopt
profile records the member order in `design.control_ports` and the Studio Spectre-to-CDL name mapping in
`design.control_bit_aliases`. See [Naming](NAMING.md) for the array-local names and single-bit form.

Flux connection points describe winding contacts, feeds, outputs and the shield return. Register words connect at
the schematic TOP and Active_TOP boundary. The Flux magnetic port order still follows the physical connection
points.
