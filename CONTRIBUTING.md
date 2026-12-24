# Contributing

Use Python 3.11+ and run `tools/check.sh`. GUI tests require an X display. Keep calculation/data contracts stable when changing presentation. Add only synthetic examples or openly redistributable material with provenance. Do not commit user model files, machine profiles, measured private data, credentials, caches or run outputs.

## Layers

`data/ownership.json` puts every module of `vco_studio` in one layer and says which layers it may import:

| Layer | Content | May import |
|---|---|---|
| kernel | catalog, graph, PDK bindings, schematics, passives, runners, records | - |
| measurement | loop gain, tank scan, common-mode test, bank AC | kernel |
| studio | the window, tool hand-off, testbench request | kernel, measurement |
| autodesign | automatic design flow, strategies, knowledge | kernel, measurement |
| delivery | stages, calibration, delivery package | kernel, measurement, autodesign |
| entry | `launch` | all |

`python tools/check_imports.py` checks it (also part of the tests). `known` lists the imports against the rule that still
exist; it may only get shorter. A new module needs a line in the table.

A layer can have a `folder`: every module in `vco_studio/<folder>/` belongs to that layer without a line of its own and is
named `folder.module` in `optional()` and in `cli_ext.py`. When a module moves into a folder, a forwarding file stays at
its old place for callers outside the package (`sys.modules[__name__] = <the module>`, so both paths are the same module).
The package itself imports the new place; the check reports an import, or an `optional()`, of a forwarding file.

Design Studio runs without the autodesign and delivery layers: the manual flow (topology, devices, schematic export,
passives, testbench hand-off, `packaged.json`) does not change, `describe` lists only the commands that can run, and a
command of a missing part ends with exit code 2 and the name of the part. Code of a lower layer that can use an upper one
calls `common.optional('name')`, which returns None when the module is not there. Commands of a module are registered in
`vco_studio/cli_ext.py`.
