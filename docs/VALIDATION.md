# Public release validation

## v1.3.0

- `VCO_STUDIO_PYTHON=<python-3.11> ./tools/check.sh` with a private X display and without `DISPLAY`: all tests pass
  (optional installed-tool contracts and, without a display, the GUI tests are skipped).
- Native checks on a licensed Virtuoso / Spectre installation with a real PDK (not shipped): class_b nmos and
  hegazi tail exported flat and as the logical split; schematic check 0 errors; the native auCDL is connectively
  identical to the Studio's source netlist (control bits `MAIN<k>` by the documented mapping); the TB Generator
  request drove `MAIN<3:0>` through its register bus and wrote schematic, config and maestro of one cell.
- Structure packs: the six schematic packs verify and pass their self-tests; the split cells, pin order, views and
  config maps match the reference export.

## v1.2.1

Validation used Python 3.11.15, Tk 8.6 and NumPy on Linux (CentOS 7 / glibc 2.17), in a clean clone with its own
HOME, TMPDIR and PATH. No Cadence tool, no Spectre run, no Virtuoso session, no Flux Studio and no magnetic fitting
tool were used; every test runs on the bundled synthetic pack, fictional bindings, synthetic CDF data and synthetic
workspaces, and keeps its temporary files in one folder that is removed at the end of the run (the clone's TMPDIR was
empty afterwards).

- `VCO_STUDIO_PYTHON=<python-3.11> ./tools/check.sh` with a private X display: 293 tests, all passed, **8 skipped**
  (the optional installed-tool contracts listed for v1.2.0 below).
- The same without `DISPLAY`: 293 tests, all passed, 19 skipped (the 8 above plus 11 GUI tests).
- New tests: `test_worklib.py` (cds.lib with INCLUDE / SOFTINCLUDE / UNDEFINE and quoted paths, library kinds, the
  static technology reader, matching by technology library / alias / fuzzy form, an ambiguous device library, lock /
  rebind / no-lock, site default, the Virtuoso check falling back to the static reading, the check running through the
  native profile under the site `sim_lock_command` prefix, the site lock (a stand-in lock command: prefix, timeout counted after the lock is held, one holder for a whole
  build, no re-queue inside it, cancel while waiting, no automatic Virtuoso check under a lock), export target and
  cell conflicts, Flux environment and
  hand-off block, `launch worklib` and `launch native export` without `--library`, the example workspace of
  `examples/make_work_library.py`, and the Work library and Device parameter mapping panels),
  `test_pdkparams.py` (synthetic planar and FinFET CDFs: fins and fingers apart, prompt head noun, contradicting and
  prompt-only matches flagged, MOM and resistor variants, the fin rule in the netlist, overrides) and
  `test_graphview.py` (every cell of every bundled structure using the schematic's wire and pin coordinates,
  the saved native drawing, graph and hashes unchanged by the display, PDK names and parameter mapping,
  ideal shorts as continuous links, the fin rule and override source in the details, structure notes). `test_ui.py` covers the page
  order, the structure notes dialog, the folded advanced tools and the circuit graph / device table.
- `launch kb check`: 29 cards, no problems. `tools/check_docs.py`: local links and documented CLI help passed.
- README (English and Chinese) commands run as written in a fresh clone: 42 each. All exit 0 except the documented
  ones: `pdk check --purpose simulate` (2), `passive check` without Flux (1), `launch gui` (stopped after 15 s), and the
  EM import / nport export, which need the user's own Touchstone file (with a synthetic `L_TANK.s3p` in its place the
  import, generation and nport export exit 0 and write `config_magnet_nport`).
- The release scanner reported zero findings for each commit (`git archive`) with the reviewed allowlist `.oss-allow`.
- Screenshots (synthetic Class-B example, `demo_a`, a fictional workspace from `examples/make_work_library.py`):
  empty, example (Topology), graph, devices, tools, notes, worklib, parammap, running, result and compact (1280×800;
  the main notebook takes 67.9 % of the width).

The Virtuoso check of a work library, native construction into it, Flux Studio interaction (including
`TFGEN_LIBRARY`), parameter recognition on a real PDK, electrical performance and signoff were not validated.

## v1.2.0

Validation used Python 3.11.15, Tk 8.6 and NumPy on Linux (CentOS 7 / glibc 2.17). No Cadence tool, no Spectre run,
no Flux Studio and no magnetic fitting tool were used; every test runs on the bundled synthetic pack and fictional
bindings, and keeps its temporary files in one folder that is removed at the end of the run.

- `VCO_STUDIO_PYTHON=<python-3.11> ./tools/check.sh` with a private X display: 249 tests, all passed, **8 skipped**
  (optional installed-tool contracts: 3 Z11, 1 Cap Array Lab, 3 external circuit optimizer, and 1 test that needs an
  installed magnetic fitting tool with its own view writers).
- The same without `DISPLAY`: 249 tests, all passed, 13 skipped (the 8 above plus 5 GUI tests).
- New tests cover structure packs (registry, shadowing, install / export / remove, tamper and `--trust-code` refusals,
  selftest, zero packs, external layout pack reporting), the PDK registry (new PDK accepted everywhere, supply from the binding,
  capability report, path-independent identity, onboarding merge), passive-structure selection with a stand-in Flux
  library (discovery order, class filtering, taps fixed by the topology, records, CLI, dialog) and per-magnet models
  (identity, Touchstone import rules, geometry warnings and confirmation, native model views on the flat hierarchy),
  the calibration contract (prediction off or generic without a binding `calibration`, synthetic coefficients only),
  the supply limit (registration and generation share the `vdd_max` rule; quantized levels stay inside the range) and
  the model-path / placeholder diagnostics.
- `launch kb check`: 29 cards, no problems. `tools/check_docs.py`: local links and documented CLI help passed.
- `launch pack verify class_b`: schema, files_sha256, api, circuit facts and the generator selftest (two cases on `demo_a`)
  passed.
- The release scanner reported zero findings with the reviewed allowlist `.oss-allow` (the project's own website
  domain in the two READMEs and the release notes).
- Screenshots: empty, example, running, result, compact (1280×800; the main notebook takes 67.9 % of the width), the
  Structure packs dialog and the Passive structures dialog (with a stand-in structure library). At 1280×800 the
  Array construction and Array switch boxes of the side panel lie inside the panel (no horizontal clipping).

Native construction, Flux Studio interaction, electrical performance and signoff were not validated in this run.
