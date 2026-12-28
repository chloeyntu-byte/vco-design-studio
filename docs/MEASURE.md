# Measuring a design by a plan

`./measure` (the same as `launch measure`) carries out a measurement plan on a generated design and, with `--post`, on its
post-layout netlist. It measures and writes a table; whether the design is good enough is judged elsewhere.

```
./measure plan  --task T -o T/plan.json                                    # the standard plan of a frozen task
./measure run   --plan T/plan.json --design GEN --out O                    # on the design
./measure run   --plan T/plan.json --design GEN --post POST --out O        # on the design and its post-layout netlist
./measure run   --plan T/accept/plan.json --design GEN --post POST --out O # after layout only: the plan brings its bias record
./measure run   --plan P --design GEN --post POST --view extracted --bias O/bias.json --out O2      # after layout only
./measure run   ... --dry-run                                              # check everything, list the points, no solver
./measure check                                                            # tools, versions, site
./measure layout-context --elements E.json --design GEN --post POST -o C/layout_context.json   # no solver
```

`GEN` is a generated design directory, `POST` the folder `post_netlist` of `launch native netlist-post`
([INTERFACE_V1.md](INTERFACE_V1.md)). `measure run` takes the simulation lock of the site (`sim_lock_command`, or
`--command-wrapper PREFIX`) for every Spectre process itself (`wrapped_by: tool` in `./measure describe`): do not wrap the
command in it, the lock is not reentrant. A prefix of `""` runs without a lock.

## The plan (`ic.measure.plan.v1`)

```json
{"schema": "ic.measure.plan.v1", "id": "vco.accept", "design_id": "<physical_identity of the design>",
 "conditions": {"TT": {"process": "tt", "temp_c": 27, "vdd_rel": 0},
                "H1": {"process": "ss", "temp_c": 80, "vdd_rel": -0.05}},
 "code_table": "delivery/lut.json",
 "groups": [
   {"id": "codes", "test": "OSC_PN", "fidelity": "delivery", "states": "all", "conditions": ["TT"], "views": ["schematic"]},
   {"id": "h1_gain", "test": "STARTUP_GAIN", "fidelity": "delivery", "states": ["min"], "conditions": ["H1"]}]}
```

| Field | Meaning |
|---|---|
| `conditions` | name → process corner, temperature in C, change of every supply relative to the design. The name is the column `corner` of the results |
| `code_table` | frozen code table (`vco.lut.v1`), relative to the plan file: the codes of the other registers at every main code. `null`: the codes the design itself gives |
| `bias` | optional: a bias record (`vco.measure.bias.v1`), relative to the plan file, with the values the design was qualified with (the delivery chain writes one beside its plan). `measure run --post` then measures the post-layout netlist only and reads it; `--bias` or `--view both` overrides that |
| `states` | `all`, or a list of `min` / `mid` / `max` (main code 0, 2^(bits-1), highest), `f_min` / `f_max` (lowest / highest frequency in the code table) and main codes |
| `views` | `schematic`, `extracted`; without it both. The view `extracted` runs only with `--post` |
| `fidelity` | `design` (7 harmonics), `delivery` (21), `converge` (32, 120 ns tstab) |
| `test` | `OSC_HB`, `OSC_PN`, `OSC_START`, `CM2F_AC`, `BIAS_DC`, `BANK_AC`, `BANK_AC_<REGISTER>`, `TANK_SCAN`, `STARTUP_GAIN` |
| `design_id` | optional: the plan is refused for another design |

A mistake in the plan, a test the structure does not have, a corner without model sections or a missing tool stops the
command before a solver starts, with the place in the plan.

The standard plan has the measurements the delivery chain qualifies a design with: every code at TT, the convergence check
of the codes the freeze used, the guaranteed band (`f_min` at H3, `f_max` at H2), the loop gain and the start-up transient of
the lowest code at H1; after layout min, mid and max at TT, the band and the start-up transient.

## Rules

- **Bias.** The plan holds no control value. The bias voltage of a current-source core at a condition is formed by the current
  mirror of the design rule ([RULES.md](RULES.md), PVT design points) and written to `bias.json`. The post-layout run reads
  it there, in the file of `--bias` or in the one the plan names, and has no method of its own: a value it does not find
  stops the command.
- **Post-layout.** Only the netlist and the model sections come from the package; registers, sources and conditions are
  those of the design. OSC_HB, OSC_PN and OSC_START can be measured; the row of any other test has the status `skipped`.
  The parasitics have the one corner of the extraction at every condition: the manifest names it (`not stated` when the
  package does not), together with the design parameters the package holds as numbers.
- **Failed points.** At the delivery and converge fidelity a point without a detected steady state (SPCRTRF-15311) is
  failed. The loop gain of a point that does not oscillate is read at its tank resonance (`qual.read_at`).
- **Again.** Points are cached below `O/points`: the same command after a cancel or a crash measures what is missing. The
  rows of a point that is measured again are replaced. One output folder holds one design and one layout.

## Output

| File | Content |
|---|---|
| `results.csv`, `results.manifest.json` | the table `ic.results.v1`; the section `run` of the manifest has the plan, the views and the post-layout package |
| `bias.json` | `vco.measure.bias.v1`: the bias of every state and condition, and where it comes from |
| `status.json` | progress and state (`vco.tool.status.v1`); `control/cancel` or SIGTERM cancels |
| `artifacts.json` | `ic.artifacts.v1`: the table and the bias record with their hashes and what they were made from |

Exit code: 0 every point measured, 1 a point failed (`last_failure.kind` in `status.json` is `retryable` for a crash, a time
limit or a missing solver), 2 invalid input or a missing tool, 3 cancelled.

## Layout context (`ic.layout_context.v1`)

What the layout did to a design, for the next design round. `measure layout-context` takes the table of parasitic
elements the annotation of the extraction wrote (`--elements`), checks it, and adds the inductance between the points the
tank inductor is contacted at, from the S-parameters of the post-layout package. It starts no solver and makes no element
of its own.

| Field | Content |
|---|---|
| `structure`, `pdk`, `design` | the design the data were taken from (`design_id`, `layout_id`, `graph_hash`) |
| `elements[]` | the elements of the table (format: `vco_studio/measure/elements.py`): real two-terminal elements under the names of the schematic. A contact of the split schematic (`OUTP__B3`) is turned into that name (`CT_MAIN/IB3/P`, `GM_N/DP`, `C0/p`) by `split.contacts` of packaged.json; ids and values are unchanged |
| `includes[]` | what the values already contain (`contact_gate`), unchanged; other fields of the table (`source`, `ground`, `cell`, `width_forms`, `fits`, `warnings`) are kept |
| `tank.f_hz`, `tank.taps[]`, `tank.l_diff_h` | contacts `{net, slot, bit}` and the differential inductance (H) between any two of them. `net` is the name the elements at that contact carry, its port left off (`CT_MAIN/IB3`, `GM_N`); `slot` is the register of a bank (with `bit`), else the slot or the kind of the module (`gm`, `fixed_cap`) |
| `from`, `notes[]` | `{name: {file, sha256}}`: what the table was made from, plus `elements` (the table) and `passive_nport`; remarks of the table, then those of the check (resistors kept and unused, device sizes other than those the data were taken at) |

The command refuses (exit code 2, nothing written) a package without S-parameters of the tank inductor, a table whose
structure or PDK is another, names the design does not have (all of them listed), and a table with an element field
`coupled` or a non-empty `corrections` or `devices`: nothing on the VCO side applies them, and `--layout-context` of the design flow refuses
them as well. Its folder takes `status.json` and `artifacts.json`
(kind `layout_context`); a folder that holds the records of another command is refused.
