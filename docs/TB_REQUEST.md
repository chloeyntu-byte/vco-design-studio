# Work-library testbench request

VCO Design Studio writes a JSON object with schema `vco.tb-request.v1`. VCO TB Generator opens it with
`vco-tbgen ui --request REQUEST.json`. The **Generate TB** action checks the edited fixture plan and creates
`schematic`, `config`, and `maestro` under one TB cell in the mapped work library. The config binds the DUT view.
Maestro prepares HB and HBNOISE with frequency, phase noise and per-supply power outputs.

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
| `analysis` | Required object with positive `frequency_hz`, positive integer `harmonics` (default 15), and a list of positive `offsets_hz` (default 10000 Hz). The editor displays frequency in GHz. |
| `corners` | Optional list of objects with `name`, `variables` and optional `enabled`. |
| `lock_command` | Optional site wrapper argv prefix. The Studio resolves `{library}` in its `sim_lock_command` before writing this field. The generator serializes work-library writes with an advisory lock on the mapped directory. |
| `delivery` | Optional L-e CLI options. The editor generates L-c. |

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
