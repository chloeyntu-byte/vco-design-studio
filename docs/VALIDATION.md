# Public release validation (v1.2.0)

Validation used Python 3.11.15, Tk 8.6 and NumPy on Linux (CentOS 7 / glibc 2.17). No Cadence tool, no Spectre run,
no Flux Studio and no magnetic fitting tool were used; every test runs on the bundled synthetic pack and fictional
bindings, and keeps its temporary files in one folder that is removed at the end of the run.

- `VCO_STUDIO_PYTHON=<python-3.11> ./tools/check.sh` with a private X display: 249 tests, all passed, **8 skipped**
  (optional installed-tool contracts: 3 Z11, 1 Cap Array Lab, 3 external circuit optimizer, and 1 test that needs an
  installed magnetic fitting tool with its own view writers).
- The same without `DISPLAY`: 249 tests, all passed, 13 skipped (the 8 above plus 5 GUI tests).
- New tests cover structure packs (registry, shadowing, install / export / remove, tamper and `--trust-code` refusals,
  selftest, zero packs, layout packs refused), the PDK registry (new PDK accepted everywhere, supply from the binding,
  capability report, path-independent identity, onboarding merge), passive-structure selection with a stand-in Flux
  library (discovery order, class filtering, taps fixed by the topology, records, CLI, dialog) and per-magnet models
  (identity, Touchstone import rules, geometry warnings and confirmation, native model views on the flat hierarchy),
  the calibration contract (prediction off or generic without a binding `calibration`, synthetic coefficients only),
  the supply limit (registration and generation share the `vdd_max` rule; quantized levels stay inside the range) and
  the model-path / placeholder diagnostics.
- `launch kb check`: 29 cards, no problems. `tools/check_docs.py`: local links and documented CLI help passed.
- `launch pack verify class_b`: schema, files_sha256, api, recipes and the generator selftest (two cases on `demo_a`)
  passed.
- The release scanner reported zero findings with the reviewed allowlist `.oss-allow` (the project's own website
  domain in the two READMEs and the release notes).
- Screenshots: empty, example, running, result, compact (1280×800; the main notebook takes 67.9 % of the width), the
  Structure packs dialog and the Passive structures dialog (with a stand-in structure library). At 1280×800 the
  Array construction and Array switch boxes of the side panel lie inside the panel (no horizontal clipping).

Native construction, Flux Studio interaction, electrical performance and signoff were not validated in this run.
