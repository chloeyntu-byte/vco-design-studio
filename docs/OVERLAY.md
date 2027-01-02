# Private overlay root

An installation can keep its own profile and data next to the shared code in one folder laid out like the
repository. Nothing in the shared code names a technology; the overlay only adds files.

## Where it is

1. `$VCO_PRIVATE_ROOT` (an empty value turns the overlay off), else
2. `private/` in the repository, when that folder exists.

`launch site` shows the overlay root in use (`overlay`) and the site file it read.

## What the shared code reads from it

| Overlay path | Used for |
|---|---|
| `config/site.json` | Site profile, after `$VCO_SITE` and `config/site.json` (a `$VCO_SITE` naming a missing file falls through and is listed as `site_file_missing`). Its key `ui.language` (`zh` or `en`) is the language of every window; without it each window keeps its own (the Studio English, the automatic design Chinese). The texts are in `data/ui/`; one without an entry appears as written |
| any repository-relative path | `site.resolve`: a stored path such as `data/...` that does not exist in the repository is looked up in the overlay (also an absolute path under this checkout) |
| `data/pdk_bindings/*.json`, `index.json` | Binding registry (source `private`, after `$VCO_BINDINGS_PATH` and site `binding_dirs`); catalog rows for `launch bindings` |
| `packs/<kind>/<family>/pack.json` | Complete structure packs (searched after site `packs_dirs`, before the bundled packs) |
| `packs/<kind>/<family>/supplement.json` | Data supplement of an installed pack (a structure pack, or an autodesign pack: `packs/autodesign/<family>/`), see below |
| `data/knowledge/cards/*.json` | Knowledge cards after the core cards (same id: the overlay card wins) |
| `data/lookup/`, `data/evidence/`, `data/papers/` | Lookup tables, evidence index and paper index when the repository has none |
| `data/coefficients.json` | Coefficient table of the automatic design: every number measured on a PDK, per structure and PDK-wide (`{pdk: {"<family>/<variant>" or "<family>" or "default": {key: value}}}`; keys starting with `_` are notes). The packs are neutral to the technology and hold no such number |
| `docs/knowledge/` | Step knowledge (lessons, step notes, envelopes) |
| `native/profiles/pdk-*.json` | Native PDK profiles, next to the repository's |
| `tools/check.sh` | Run by `tools/check.sh` after the shared checks (when `$VCO_PRIVATE_ROOT` is not set) |
| `AGENTS.md`, `skills/<name>/SKILL.md` | Local agent instructions; read them when they exist |

## Pack supplements

`supplement.json` (`schema` `vco.pack.supplement.v1`, `id` = the pack id) sits in a folder named like the pack. Its
files overlay the pack's files by relative path, except `pack.json`, Python files and, unless
`replace_variant_files` is true, the variant files (topology, schematic, ui, template). Its `provides` adds the
resources the pack does not declare (for example `lookup`, `limits`, `papers`, `evidence`, `knowledge.cards`) and
`legacy_paths` adds path aliases. A supplement carries data only and is not part of the pack identity
(`files_sha256`); records list it under `supplements` in the pack provenance.

A supplement that cannot be merged (unreadable, wrong `schema` or `id`, Python files) is an error of `launch pack list`
beside a structure pack. Beside a pack of another kind it is a warning there (`<kind> supplement not merged: ...`: the
pack is used without the supplement's data), and `./autodesign pack list` shows it as an error of the autodesign pack.
The supplement of an autodesign pack typically holds the design notes, the knowledge cards and the recipes whose notes
name the technologies; lookup fragments, limits and evidence are in the supplement of the structure pack.

## Site keys for local data

| Key | Meaning |
|---|---|
| `default_binding` | Binding id of new projects and of the template source binding (default `demo_a`) |
| `switch_device_aliases` | `{stored name: nmos or switch_lvt or rf_lvt_constructed}` for `switch_device` names older projects stored |
| `mom_model` | Python file (repository or overlay relative) that replaces `mom_c`, `mom_c_shield` and `mom_body_um` |

A binding's `bank_switch_role` with `"default": true` makes `switch_lvt` the switch device of new projects.

## Publishing without the overlay

`tools/publish_public.py` exports the committed tree without `private/` and without the paths listed under
`exclude` in `private/publish.json`. `packs` there names the structure packs that are published and `with_packs` the files
that go with a pack (`{path: [families]}`: tests and fixtures about that structure). `--pack-zips DIR` writes every structure
as one zip, `--scan` runs a release scan, and `--commit-to` commits the result into another checkout (never pushing).
