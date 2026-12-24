# Automatic design: changelog

Versions of the automatic design (`./autodesign --version`). Design Studio keeps its own `VERSION` and `CHANGELOG.md` at
the repository root.

## 1.1.0 - 2026-12

- Design recipes are packs of the automatic design: `<family>.autodesign` (`packs/autodesign/<family>/`, pack kind
  `autodesign`, `recipes/<variant>.json`), read by `vco_studio/autodesign/recipes.py`. The recipes are those the
  structure packs carried; the design of every structure is unchanged. A structure pack 1.0.0 with its own
  `design_recipe` still works. See [docs/PACKS.md](../../docs/PACKS.md).
- A structure without a recipe: `autosize`, `run`, `step run | init | context | tool`, `campaign`, `ratio-design`,
  `flow-calibrate` and `recipe --family` stop before they write or start a solver (exit code 2, missing dependency, the
  name of the pack). `describe --json` lists under `blocks` the structures that have one.
- `./autodesign pack list | info | verify | install | remove | export`: the pack command of `launch`; `pack list` shows
  the autodesign packs in full (usable or not and why, a private supplement that could not be merged).
- `./autodesign recipe` (it was a command of the delivery chain).
- Named recipes: a pack may hold several recipes of one structure (`profiles`); the default is read unless a name is
  given to `recipes.recipe()`. No command chooses one yet.
- Coefficients: numbers measured on a PDK are read from the site's `data/coefficients.json` only; an autodesign pack
  gives technology-neutral ones (`"*"`).
- `cmr-design --spec FILE`.

## 1.0.0 - 2026-12

The first version of its own; this round added:

- An entry of its own, `./autodesign` (or `python -m vco_studio.autodesign`), with its own `describe --json` (tool
  contract v1.6) and version. The same commands keep answering under `./launch`. The files it reads and writes are listed
  in [docs/AUTODESIGN_FILES.md](../../docs/AUTODESIGN_FILES.md).
- A flow table: every design step in one table, grouped in eight stages; skippable steps (`run --skip`); `step list` and
  `step show` print it.
- Flow options of the cell design (`run --set cell.KEY=VALUE`, `autosize --flow-opt`).
- Strategy slots (bias, second harmonic, gain knobs, base candidates) a structure pack or one run (`--use`) chooses.
- `status.json` of `run`, `step run` and `autosize` with one entry per stage, heartbeat and cancel.
- `step` commands work when the delivery chain is not installed (before, every command failed then).
