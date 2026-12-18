# Native schematic export

Generate a design before exporting it. For a standalone logical split with the bundled Class-B CMOS seed:

    ./launch project class_b --variant cmos --output example-project.json
    ./launch generate example-project.json --output example-design
    ./launch native export example-design --hierarchy split --no-layout --library Demo --cell VCO --workspace . --output native-out

The exporter writes SKILL, the packaged graph, a names table and a request receipt before native execution.
Active_TOP contains the core and tuning devices. Passive_TOP contains the magnet cells and the connections that return
the independent Active contacts to the tank. The top level instantiates and connects both.

Pass `--interface` with a [vco.interface.v1](INTERFACE_V1.md) file from the external layout tool. Both bare
`--hierarchy split` and `--hierarchy split --no-layout` can prepare a logical split. The latter ignores
a neighboring interface file. Provide `--snp` for the Passive n-port and --segmented-fit for its
segmented model. --decap-from accepts a DECAP or layout receipt with matching identity. --flux-interface cross-checks
the Active interface used for EM. --magnet-views selects the magnet electrical model configurations.

Use native netlist-post with a verified split receipt and an interface carrying the extracted Active deck and frozen
Passive data. It checks the port order and source digests before exporting the composite netlist. Use postcal --dry-run
to inspect the control sweep and fixture ports before running extracted-netlist calibration.
