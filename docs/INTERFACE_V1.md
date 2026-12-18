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
