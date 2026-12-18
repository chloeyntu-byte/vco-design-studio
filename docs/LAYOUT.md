# Layout generation

Class-B, Du, Hegazi, Lim and Murphy have a layout pack. Inspect installed variants with launch pack info and
validate them with launch pack verify. Templates describe placement, magnet and device modules, wiring and rings.

Select the rule data in the design binding with layout.roles (an inline role map or a file path) or layout.rules.
Model terminal frames and GDS mappings belong to the binding. The fictitious
[example layout stack](../examples/layout_roles.json) uses M1 through M9 and AP for offline checks.

    ./launch layout options --emit class_b nmos
    ./launch layout plan example-design --out layout-plan

A footprint-only plan uses --footprint. A geometric plan needs a compatible Flux profile for exact coil shapes.
The layout export, lvs, drc and rcheck commands consume user runtime profiles. For split layout add --hierarchy split
or --interface to emit an interface. A compatible --passive-switch document supplies a new magnetic structure and
its validated parameters. See [API](LAYOUT_API.md) and [parameter sources](LAYOUT_PARAMS.md).
