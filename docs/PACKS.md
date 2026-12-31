# Structure packs

A structure family (its topology templates, packaging specs, drawings and notes) lives in a **structure pack**: a
self-contained folder with a `pack.json` manifest (schema `vco.pack.v2`, or `vco.pack.v1`:
[data/schemas/vco.pack.v1.schema.json](../data/schemas/vco.pack.v1.schema.json); v2 is v1 with `license` required and
an optional `block`, the kind of circuit block, default `vco`). An installed pack makes its family
appear in the Studio, in the CLI (`launch catalog`, `baselines`, `describe`, `project` ...) and in the design flow.
Without the pack the family is absent everywhere, and a project that names it is refused with `PackNotInstalled`.
Code: `vco_studio/kernel/packs.py`.

**What ships.** The public repository bundles Class-B: its schematic pack and its autodesign pack. Every other structure
(Du, Guo, Hegazi, Lim, Murphy) is a zip of its own with both packs, not part of the repository; the program is the same.
Download links, checksums and installation: [README](../README.md#structure-packs-where-to-get-them-and-how-to-install). The
`demo_a` binding is fictional. Pack generation and self-tests run offline with that binding.

Schematic packs live at `<pack root>/schematic/<family>/`. The other kinds belong to other tools: `<family>.layout`
(layout tool), `<family>.autodesign` (automatic design flow), `<family>.passive` and `<family>.solver` (passive
structure tool), `<pdk>.pdk` and `<name>.block`, each under `<pack root>/<kind>/<family>/`. Several tools can share one root. Studio lists such a pack's
metadata with the status `external` and never checks, loads or removes it; one it cannot read is a warning, not an
error.

The automatic design is part of this package, so its packs (`<family>.autodesign`: the design recipes of a family,
`recipes/<variant>.json`, `vco_studio/autodesign/recipes.py`) are a special case: they are listed as `external` like the
others, and a broken one never changes the status of the list, but `launch pack verify`, `install`, `remove`, `export`
and `verify --write-manifest` work on them when the automatic design is installed (`packs.HANDLERS`). A zip that holds a
structure pack and its autodesign pack installs both. `./autodesign pack list` shows these packs in full: usable or not,
and why.

A schematic pack may hold:

| path | content |
|---|---|
| `pack.json` | `id`, `kind`, `family`, `name` / `summary` (`en`, `zh`), `version`, `order` (UI order), `api` (`ds: ">=1.2.0"`), `requires`, `license`, `catalog` (`family` or `reference_baseline`), `ui` flags, `provides`, `files_sha256` |
| `topologies/<variant>.json` | structure template (electrical graph, defaults) and the circuit facts (`electrical`, below) |
| `schematic/<variant>.json`, `<variant>.ui.json` | packaging spec and paper-style drawing ([SCHEMATIC.md](SCHEMATIC.md)) |
| `papers/index.json`, `papers/figures/*` | paper index fragment and figure crops (only for packs whose license allows it) |
| `knowledge/structure.md`, `knowledge/cards/*.json` | structure notes and family-specific knowledge cards |
| `concept.json` | concept overview per variant; `drawing.ConceptViewer` reads it (the Studio main window no longer shows it: the Topology page and the Structure notes cover it) |
| `magnets.json` | magnet recipes used as the stock structure of the passive-structure selection ([PASSIVE.md](PASSIVE.md)); optional `new_projects`: the selection a new project of a structure states, when it differs from the recipe |
| `selftest.json` | reference projects with expected identities (below) |
| `hooks/__init__.py` | optional Python for behaviour that cannot be data (the example pack has none), e.g. a design strategy of the pack's own (below) |
| `README.md`, `LICENSE` | what the pack is and its license |

### Electrical facts (`electrical`)

The topology file's top-level `electrical` section states what the circuit is, independent of how it is designed:

```json
"electrical": {
  "output_dc": "vdd",
  "cm_modes": [{"name": "cm", "nodes": {"OUTP": 0.5, "OUTN": 0.5}, "ref": "S", "role": "design"}],
  "power_knob": {"param": "vdc", "sign": 1},
  "tail_r": {"refused": "a tail current source already sets the current"},
  "modules": {"C0": {"can": ["remove"], "removed": "open"}}
}
```

`output_dc`, `ic_rule`, `cm_modes`, `winding_scales`, `power_knob`, `tail_r` and `modules` are all optional; code reads them through
`catalog.electrical(family, variant)`, which fills in the defaults, and `packaged.json` exports them to the other tools
([field list](INTERFACE_V1.md#electrical-facts-and-slots)). `cm_modes[].role` is `design` when a network of the structure is tuned to
twice the oscillation frequency in that mode and `reported` when the mode is only observed (default: the first mode is
`design`). `tail_r` gives the source terminals of the core per side (`n`, `p`), or `refused` with the reason. `modules` names the fixed
capacitors a project may take out ([Optional modules](SCHEMATIC.md#optional-modules)): `removed` `open` leaves their nets as
they are, and `with` lists capacitors that go together with this one. Packs
written before this section keep the same fields in `design_recipe`, which is still read.

A structure pack states what the circuit is, and nothing about how it is designed. The bundled packs (version 1.1.0)
hold no `design_recipe` and no `coefficients.json`: Design Studio, the testbench request and the measurements need
neither. A pack of version 1.0.0, which carried both, is read as before.

## Design recipes: the packs of the automatic design

How the automatic design tunes a structure is a pack of its own, `<family>.autodesign` at
`<pack root>/autodesign/<family>/` (`vco_studio/autodesign/recipes.py`):

| path | content |
|---|---|
| `pack.json` | schema `vco.pack.v2`, `kind: autodesign`, `requires` the structure pack with the version range the recipes were written for, `api` (`autodesign: ">=1.1.0"`), `provides.recipes`: `[{variant, recipe, profiles}]` |
| `recipes/<variant>.json` | `{schema: vco.autodesign.recipe.v1, family, variant, recipe}`: the strategies of the structure and their parameters (below), base candidates, `osc_power`, `hb`, `tail_r.auto_stage` |
| `recipes/<variant>.<name>.json` | optional: another complete recipe of the same structure, listed under `profiles` as `{name: file}` and read by name (`recipes.recipe(family, variant, profile)`); the entry `recipe` is the default |
| `coefficients.json` | optional, technology-neutral numbers only (`"*"`); a number measured on a PDK belongs to the site's `data/coefficients.json` ([OVERLAY.md](OVERLAY.md)) |
| `knowledge/structure.md`, `knowledge/cards/*.json` | optional design notes and knowledge cards (`provides.knowledge`) |
| `hooks/__init__.py` | optional Python that registers a strategy of the pack's own (`provides.hooks`; installing needs `--trust-code`) |

A recipe refers to the circuit only by name: a `two_f` knob is a project parameter of the structure
(`catalog.parameter_names(family, variant)`) or one of its winding scales, a network variable is an instance of the
template with that parameter, `mode_nodes` are the nodes of the structure's design CM mode. `launch pack verify
<family>.autodesign` checks every recipe against the installed structure pack.

Without the pack the structure is there for Design Studio and missing for the automatic design: `autosize`, `run`,
`step run`, `campaign`, `ratio-design`, `flow-calibrate` and `recipe --family` stop before they write a file or start a
solver, with exit code 2 and the name of the missing pack; `./autodesign describe --json` lists under `blocks` only the
structures that have a recipe. With both a structure pack 1.0.0 (its own `design_recipe`) and an autodesign pack
installed, the autodesign pack decides when it is usable (its `requires` is met), else the structure pack's own recipe
is read.

Lookup-table fragments, known limits and measured evidence are data of one technology: they stay in the private
supplement of the structure pack (`provides.lookup`, `limits`, `evidence`).

### Design strategies (`strategies` of a recipe)

The design flow is the same for every structure; what differs between structures is in four slots, each filled by a strategy registered by
name (`vco_studio/autodesign/strategies.py`; `launch step list --family F --variant V` shows the choice per step):

| slot | what it decides | built-in strategies |
|---|---|---|
| `bias` | which parameter sets the power and how the bias behaves over codes and PVT | `current_source` (bias voltage VDC, per-code bias table, current-mirror replica), `self_biased` (core width, supply plan) |
| `harmonic_2f` | the 2f (common-mode return) design | `none`, `aux_per_code`, `ratio`, `cmr_z11` |
| `gain_knobs` | the knobs of the gain recovery, their order and tiers | `registry` |
| `candidates` | the base redesign candidates after the template | `recipe_list`, `none` |

```json
"recipe": {
  "strategies": {"bias": "current_source", "harmonic_2f": "aux_per_code", "gain_knobs": "registry", "candidates": "recipe_list"},
  "two_f": {"step": "aux_per_code"}, "gain_knobs": [], "base_candidates": []
}
```

An entry is a name or `{"name": ..., <parameters>}`. The parameters of the built-in strategies are
`electrical.power_knob` (sign, max_v) and the recipe fields `two_f` (knobs, vars, ...; `ratio` also takes `grid`), `gain_knobs` and `base_candidates`
(a knob is one of the structure's project parameters, `catalog.parameter_names(family, variant)`, or one of its winding scales);
a recipe without `strategies` is read from those fields alone. A declaration that contradicts them is refused by
`launch pack verify`. To tune a structure another way, register a strategy (a class with the slot's method table,
`strategies.METHODS`) in the `hooks/__init__.py` of the autodesign pack (or of a structure pack 1.0.0) and name it in
this line; the steps and the flow table do not change. For one run, `launch run --use harmonic_2f=none` (or another slot) overrides the pack's choice and is recorded.

### Part strategies (`component:<role>`)

The replaceable parts of a design are listed in `slots[]` of its `packaged.json` ([INTERFACE_V1.md](INTERFACE_V1.md), "Electrical facts and
slots"): `role` says what the part is for, `impl` which kind it is, `params.knobs` which project parameter sizes it and
`registers` how its code works. The design flow reads them in one place (`vco_studio/autodesign/components.py`) and hands
each part to the strategy registered under the slot `component:<role>` with the name of the implementation. Another kind
of array therefore needs a registered strategy; the steps and the flow table do not change.

| slot | method | called by | does |
|---|---|---|---|
| `component:bank` | `pretune(ex, project, cell, tag)` | bank | designs the array on its own: sets its sizing knobs in `project`, returns the record (None: start values kept) |
| | `resize(project, factor)` | presize, realize, codes, recover, explore | scales the capacitance as far as it is legal, the aux bank with it; returns the factor applied |
| | `coarsen(project)` | codes, recover | at the smallest legal unit: one bit fewer; returns the bits, None when it cannot |
| | `codes(project)` | every step that measures codes | the representative codes: lowest frequency, middle, highest frequency (default: from `registers`) |
| `component:aux_bank` | `track(project, cell)` | seed | lets the aux code follow the main code where the structure needs it; returns the record or None |
| | `follow_pretune(project, before)` | bank | keeps the aux switches when the pre-tune changed the shared switch knob |
| | `calibrate(ex, project, cell, ev, codes, quick, prev_aux, judge)` | twof, recover, explore | the aux code of every measured main code; returns (evaluation, project, codes, record) |
| | `bracket(project, table)` | calibrate (delivery) | the aux codes worth measuring at one main code, from its CM table; None: a coarse search |
| | `size(ex, project, cell, codes)` | twof, recover, explore | does the range reach the 2f alignment; returns the record with `chosen_factor` |
| | `resize(project, factor)` | twof, recover, explore | applies that factor |
| | `other_codes(project, code)` | codes | aux codes to try when an end code does not start |
| | `loads_tank(project)` | recover | is the aux switch width a gain knob |
| `component:tail_r` | `applicable(ctx)` | recover | None, or why the gain recovery does not use the array on this design |
| | `install(project, value, cfg)` | recover | writes the array with one code or a table {main code: code} into a trial project |
| | `stage(ex, project, cell, ev, codes, rec, info, ctx, src, broken, recovery_cell, failed)` | recover | the whole stage: measure, select, verify; returns the verified design or None |
| | `select(model, codes, cfg, **limits)` | the stage | code table and unit resistance from the fitted measurement |
| | `correct(table, h1, model, cfg, need, **limits)` | the stage | the table after a verified code came out short of gain |

Every strategy also has `unsupported`: None, or why the flow cannot use this known implementation yet. Built in:
`bank.binary`, `aux_bank.binary`, `tail_r.binary` (modules `bank_binary.py`, `aux_bank_binary.py`, `tail_r_binary.py`) and
`tail_r.thermometer`, which is known and refused: the testbench drives a register with the binary digits of its code.

```python
# hooks/__init__.py of a pack ("provides": {"hooks": "hooks"}, installed with --trust-code)
from vco_studio.autodesign import components as C, strategies

class FtBank(strategies.Bank):              # AuxBank / TailResistor for the other two roles
    name = 'bank.ft'                        # the `impl` the generator writes into slots[]
    doc = 'F-T array: a fixed unit, no switch to tune'

    def pretune(self, ex, project, cell, tag):
        project['parameters'][C.knob(project, C.BANK, 'switch_width')] = 1.0
        return {'chosen': {'bank_switch_scale': 1.0}}

strategies.register('component:bank', FtBank())
```

The base classes bring a default for what an array need not state (`codes` from `registers`: 2^n codes on n binary lines,
n + 1 on n thermometer lines; `resize` within the PDK limits). What the flow does with a part:

- `impl` with a strategy: that strategy. `launch run --use component:bank=bank.ft`, or a line in the recipe's `strategies`,
  names another one.
- `impl` null (switched off): the steps skip the part. An open `tail_r` slot is the one the gain recovery may fill
  (`tail_r.binary`); `--use component:tail_r=none` or the recipe's `tail_r.auto_stage: false` keeps it empty. `none` is also
  accepted for `component:aux_bank`: no step designs the bank.
- `impl` without a strategy: the first step that needs the part stops before it writes anything (exit code 2, "unsupported
  bank.ft, no component:bank strategy"); the design state stays at that step and goes on once the strategy is there.

`launch step list --family F` shows the parts and their strategies per step, `./autodesign describe --json`
(`capabilities.component_slots`) the implementations with a strategy, and the cell record says in `components` which
strategy each part had.

`ui` flags: `independent_aux: false` (no independent aux control in the Studio), `keep_target_cell: true` (keep
`VCO_<family>_<variant>` as the Virtuoso cell name). `catalog: reference_baseline` lists the pack under
`launch baselines` instead of `launch catalog`; both appear in the Studio structure picker.

Other manifest sections read by core through `packs.setting(family, section, key, default)` (the default is the
behaviour without the pack): `flags.*`, `native.*` and `guidance.{variant, mechanism, fallback}` (the mechanism
candidates proposed by the noise guidance, in `fallback.rank` order).

Shared data are merged from the core part and the packs (core first, then packs by id): knowledge cards (structure and
autodesign packs), lookup table fragments, known limits, the evidence index, the paper index and magnet recipes. A logical reference to a pack file is
written `pack:<id>/<rel>`.

## Pack roots

Roots are searched in order; the first pack with an id wins:

1. `$VCO_PACKS_PATH` (`os.pathsep`-separated folders),
2. `packs_dirs` in the site profile (`config/site.json` or `$VCO_SITE`; relative entries are repository-relative),
3. `<repo>/packs` (bundled). `VCO_PACKS_BUNDLED=0` disables it.

A pack shadowed by one with the same id in a higher-priority root is a warning (`launch pack list` shows both roots
and each row's `shadows`). Two packs with one id at the same priority level are an error.

`$VCO_STUDIO_SCHEMATIC_DIR` (`<dir>/<family>/<variant>[.ui].json`) still overrides a pack's packaging spec and
drawing.

## Commands

```
launch pack list                              installed packs (root, source, shadows), roots, duplicates, warnings, errors
launch pack info <id>                         manifest, file count, files_sha256 digest, packs that require it
launch pack resolve <ref> [<ref> ...]         path of pack:<id>/<file>, core:<file> or an old repository path
launch pack verify <id> [--write-manifest] [--no-selftest] [--write-selftest]
launch pack install <dir|zip> [--to ROOT] [--trust-code] [--force]
launch pack remove <id> [--from ROOT] [--force]
launch pack export <id> --out <zip>
launch pack new <family> [--to ROOT]
```

- `verify` checks the schema, `files_sha256`, the `api` requirement, every variant's circuit facts (`electrical`), the
  design recipe of a pack that still carries one (`recipes`: `not_declared` otherwise), the coefficients and, unless
  `--no-selftest`, the selftest. For an autodesign pack: schema, `files_sha256`, `api`, `requires`, every recipe read
  and compared with the structure pack (`recipes`), and no number of one technology (`coefficients`). `--write-manifest` refreshes `files_sha256` first (after editing pack
  files); `--write-selftest` records the selftest values first (maintainers, after a reviewed change).
- `install` checks the schema, `api.ds`, `requires`, `files_sha256` and id clashes before copying. A pack that carries
  Python (`*.py`, `provides.hooks`) runs code when used: `install` lists the files and needs `--trust-code`. `--force`
  installs a second copy that shadows an existing one. Without `--to` the target is the first non-bundled root, else
  the bundled one. A zip may hold several packs: the schematic ones are installed, after every check of all of them,
  and the others are left to their tools. A zip may not contain absolute or `..` paths. Its `PACK_SHA256SUMS` must
  match; a zip of an older version without that file is accepted (its `files_sha256` is still checked).
- `requires` entries name an id and optionally a version range: `>=`, `>`, `<=`, `<` and `==` clauses joined by commas,
  for example `">=1.2,<2"`. `api.ds` takes the same ranges. A pack whose requirement is not met is not loaded.
- `remove` is refused while another installed pack requires the id (`--force` overrides). `--from` picks the root
  when the pack exists in several.
- `export` writes a zip `<kind>/<family>/...` whose `pack.json` carries a fresh `files_sha256`, with
  `PACK_SHA256SUMS` (`sha256sum` lines of every other member) at the root; an existing output file is refused.
- `list` gives per pack `id`, `kind`, `block`, `version`, `root`, `source`, `provides`, `requires` (each with `ok`:
  true, false, or null when no pack of that kind is visible), `code`, `license` and `errors`.
- `new` scaffolds an empty pack (`version 0.1.0`, `api.ds` = this version) for you to fill.

**Selftest** (`selftest.json`, schema `vco.pack.schematic_selftest.v1`): each case names a `variant` and a `binding`
(registered PDK id); `verify` builds `catalog.default_project(family, variant, binding)`, generates it (no simulation)
and compares `graph_hash`, `physical_identity` and the SHA-256 of `circuit.scs` / `tb.scs`. A case whose binding's
model files are not on the host is `skipped`, not failed. Without `selftest.json`, `--write-selftest` creates one case
per variant on the default binding (`demo_a`).

## Studio

The header button **Structure packs** opens a dialog with the same functions: the installed packs (id, kind, family,
version, source root, shadows / warnings, whether it carries code), install from a zip or a folder (asks before
installing a pack with Python code), remove (asks; asks again when another pack requires it; asks for the root when a
pack exists in several), verify (selftest included) and refresh. After install or remove the structure buttons and
the variant list are rebuilt without a restart; when the current family was removed the Studio switches to the first
remaining one.

## Python API

`packs.installed(kind)`, `packs.get(id)`, `packs.require(family, kind)` (raises `PackNotInstalled`, a `ValueError`),
`packs.families(kind)`, `packs.setting(family, section, key, default)`, `packs.collect(resource, kind)`,
`packs.papers()`, `packs.resolve(ref)` for `pack:<id>/<rel>` and `core:<rel>`, `packs.ref_of(path)`,
`packs.reload()`; `Pack.path(rel)`, `Pack.variant(v)`, `Pack.coefficients()`, `Pack.hook(name, default)`,
`Pack.provenance()`.

## Identity and records

No pack path or root enters `graph_hash`, `physical_identity` or `binding_identity`. Freeze and delivery records and native
receipts record the packs used (`packs`: id, version, `files_sha256` digest, root) for
provenance only; they are never hashed.
