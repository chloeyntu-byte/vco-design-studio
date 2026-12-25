# Measure layer: changelog

Versions of the measurement tool (`./measure --version`). Design Studio and the automatic design keep their own.

## Unreleased

- A plan may name the bias record it is delivered with (`bias`). `measure run --post` then measures the post-layout netlist only
  and reads the bias there, without `--bias` and `--view`. A plan without it runs as before.

## 1.0.0

- `./measure run --plan P --design GEN [--post DIR] --out DIR`: a measurement plan (`ic.measure.plan.v1`) carried out on a
  generated design and on its post-layout netlist, with one result table (`ic.results.v1`), a bias record, `status.json`
  and `artifacts.json`. `./measure plan` writes the standard plan of a frozen task, `./measure check` says whether tools
  and site are ready, `./measure describe` is the tool contract. `launch measure ...` is the same.
- `run_tests(post=DIR)`: the folder of `native netlist-post` as the device under test (OSC_HB, OSC_PN, OSC_START). Rows
  have `view=extracted` and the `layout_id` the package states. A test that an extracted netlist does not allow gives rows
  with the status `skipped` and starts nothing. Needs VCO TB Generator 1.5.9.
- `startup_gain`: the loop gain at start-up as a metric of the vocabulary (version 3), read by the rule of docs/RULES.md.
- The current mirror of a bias voltage is here (`measure/bias.py`); the design steps use it from here.
- Module words and flags of the table are the lists `part_role` and `result_flag` of vco-shared.
