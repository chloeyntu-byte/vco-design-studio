# Work-library testbench request

VCO Design Studio writes a JSON object with schema `vco.tb-request.v1`. VCO TB Generator opens it with
`vco-tbgen ui --request REQUEST.json`. The **Generate TB** action checks the edited fixture plan and creates
`schematic`, `config`, and `maestro` under one TB cell in the mapped work library. The config binds the DUT view.
Maestro prepares DC, HB and HBNOISE with frequency, phase noise, FoM and per-supply power outputs.

| Field | Type and meaning |
| --- | --- |
| `schema` | Required string `vco.tb-request.v1`. |
| `workspace` | Required absolute artifact directory. Native receipts, logs and run inputs are written here. |
| `cds_lib`, `library_path` | Required absolute paths to the selected mapping and its work-library directory. |
| `dut` | Required object with OA `lib`, `cell`, `view` and optional `symbol_view` (defaults to `symbol`). |
| `maestro` | Required object with `lib` (the DUT work library), a distinct `cell`, `view` set to `maestro`, and `test`. The Studio suggests `<DUT>_TB`. |
| `ports` | Required list of scalar `name`, `net`, `direction` and `role` objects. Roles are `supply`, `ground`, `output_p`, `output_n`, `bias`, `control`, `register`, `external`, `unused` and `unknown`. Assign an explicit role to every port. Ground uses net `0`. L-c requires one positive and one negative output net. |
| `buses` | Optional list of original OA bus names such as `MAIN<3:0>`. Include each expanded member in `ports`. The Studio sends one entry per multi-bit register word. The generator creates one DUT terminal connection for each entry. |
| `supplies`, `controls` | `supplies` is required and `controls` defaults to an empty list. Driver objects use `name`, `positive`, `negative`, `value` (a numeric string or a variable name), plus `domain` for a supply or `kind` (`voltage` or `current`) for a control. List the core rail first for oscillator initial conditions. |
| `registers` | Optional objects with `name`, `width`, `members_lsb_first`, `code_variable`, `vdd`, `vss`, `implementation` (`veriloga`) and optional `invert`. Members name fixture nets. |
| `variables`, `temperature_c` | Required numeric design variables, including an integer default for each code variable. Temperature defaults to 27 °C. |
| `models`, `runtime` | Optional ordered model inclusions with `path` and optional `section`, plus a runtime object with `virtuoso`, `environment_script`, `timeout_seconds` and `min_free_bytes` as needed. |
| `analysis` | Required object with positive `frequency_hz`, positive integer `harmonics` (default 15), and the noise offsets: `noise_sweep` (`start_hz`, `stop_hz`, `scale` `log` or `linear`, `points` per decade or in all) or a list of positive `offsets_hz`. `dc_operating_point: true` adds a DC analysis that saves the operating point. The Studio sends 100 kHz to 10 MHz, `log`, 1 point per decade, and the operating point; the editor displays frequency in GHz. |
| `model_group_file` | Optional absolute path of a Maestro setup file (`.sdb`) whose model groups the generator loads. The Studio does not set it; it is chosen in the editor. |
| `corners` | Optional list of objects with `name`, `variables` and optional `enabled`. |
| `lock_command` | Optional site wrapper argv prefix. The Studio resolves `{library}` in its `sim_lock_command` before writing this field. The generator serializes work-library writes with an advisory lock on the mapped directory. |
| `delivery` | Optional L-e CLI options. The editor generates L-c. |
| `structure` | The circuit facts of the design, for the generator's suite level (`--level suite`): `bias` (`scheme` `current_source` with the bias `variable` and, when the bias device is found, its `replica`: device, role, terminal roles in netlist order, model, parameter text, supply variable, sweep; or `self_biased`), `two_f` (`sweep_register`: the register swept with the 2f test, null without one), `cm_modes` (the common-mode modes of a structure with a network tuned to 2 f0, else empty: name, `nodes` {DUT node: weight}, `ref` node or null, `role`; names in this design's naming), `tail_r` (a tail-resistor array exists), `hierarchy` (the packaging of the native DUT export, `flat` or `split`: the design's own, or the `hierarchy` argument of `build_request` when an existing export differs), `core` (core devices with their drain node and their instance path in the reference netlist and in the native export: `<module>.<device>` flat, `Active_TOP.<module>.<device>` split, from the names table of `packaged.json`), `internal_nodes` (split only: the path of a mode node that is not a DUT port: a net that crosses between Active_TOP and Passive_TOP is its contact net `<net>__<use>` at the top of the DUT, the contact of the core devices' module when there is one, `SN__GM`; a net that stays inside Active_TOP is `Active_TOP.<net>`), `banks` (one entry per capacitor bank `CT_R3_<register>` for the stand-alone bank test, the definition of `launch bank-ac`: the bank subcircuit of the reference netlist with the role of every terminal in netlist order, the bank cell of the native export `<DUT cell>_<suffix>` with the role of every symbol terminal, the common-mode level `VDD*0.5` and the logic supply `VDDB` or `VDD`). When the bias device's source sits on a binary tail-resistor array, `replica` also carries the array as `pvtdesign.Mirror` does: `terminals` with one `source`, `subckts` (the array cell and its inverter from the generated circuit, names prefixed `VCO_BIAS_`) and `array` (cell, terminal roles in netlist order, bits, the number of replica devices on the array, the tail code variable `TAIL_CODE`, the logic supply); without the tail register variable or with a thermometer array there is no replica and `replica_note` says why. The generator builds the 2f impedance test only with `cm_modes` (VCO TB Generator 1.5.1 or later), the bias replica test only with a current-source bias and a bank test per `banks` entry; lower levels ignore the section. |
| `netlist` | The DUT netlist of the generator's command-line Spectre back end: `generated_dir` (this design directory), `file` (`circuit.scs`), `subckt` (the top subcircuit). |
| `initial_conditions` | The structure's start-up kick as expressions of the testbench variables (`ic_rule`, else +-0.5 mV on the outputs around the output DC level); nodes below the DUT are written `DUT.<node>`. Used by the suite level. |

For a four-bit MAIN word the request sends `"buses": ["MAIN<3:0>"]`, member rows in `ports`, and
`"members_lsb_first": ["MAIN<0>", "MAIN<1>", "MAIN<2>", "MAIN<3>"]` on `REG_main`. The DUT is wired in the
order of its OA bus while the register driver codes count from bit 0. AUX and TAIL follow the same convention.
A one-bit word uses a single member row, for example `MAIN<0>`.

With a selected work library, use **Advanced tools → Open VCO TB Generator** in the Studio or run:

```sh
./launch tb --project design.json --open-ui
```

Omit `--open-ui` to prepare the request without opening the editor. The Studio exports the selected DUT if its cell
is absent. When the cell exists, the Studio requires its schematic and symbol and the generator checks the symbol
interface against the request. The selected existing DUT supplies the circuit for that run. The Studio searches for a
nearby checkout, then site `tools.tbgen` and `VCO_TBGEN_PATH`, then the folder chosen earlier, then any sibling
folder that contains the generator (found by content, so a versioned release folder such as
`vco-testbench-generator-1.2.2` is found; the highest version wins). If discovery fails, the UI offers a folder
picker: the release folder or the folder that contains it is enough, and the choice is remembered in
`~/.vco-design-studio/tool-folders.json` (`VCO_USER_STATE` moves that folder). Opening the generator again reuses
its open window with releases that support it (1.2.2 and later).
Use the corresponding VCO TB Generator release with work-library request support.

The scriptable path converts the same request into a fixture spec and uses the same plan and materialization:

```sh
vco-tbgen from-design-lab REQUEST.json --level L-c --output spec.json
vco-tbgen plan spec.json --output plan.json
vco-tbgen materialize spec.json --plan plan.json --output materialized.json
```

CLI materialization refuses a same-name cell. The editor asks for replacement consent, checks that the cell revision
still matches and that no OA locks are present, and records the original-cell backup in the generation receipt.
Close the targeted cell in Virtuoso before replacement. The backup and the work-library directory must be on the
same filesystem. Keep the receipt directory with the Maestro setup because it contains the initialization stimulus.
