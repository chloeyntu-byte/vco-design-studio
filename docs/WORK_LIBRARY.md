# Work library and PDK lock

A project can bind one **existing library of your Virtuoso workspace** as its *work library*
(`vco_studio/worklib.py`). Three things follow from it:

1. **PDK lock.** The library is attached to a technology library. That attachment names the PDK, so the project
   binding is locked to the registered binding that declares this technology library.
2. **Native export into the library.** Native builds create the new cells in the work library, so the Library
   Manager of your workspace shows them next to your own cells. A cell that already exists (the top cell, its
   `cell__*` sub-cells and `cell_*` cells) is refused unless you confirm in the Studio or pass `--overwrite`.
3. **Flux hand-off.** The EM hand-off to Flux Studio names the same workspace, `cds.lib` and library.

Without a work library nothing changes: native builds go to the library named on the Design page (a new library under
the output folder unless the workspace already defines one of that name), or to `--library` on the command line.

## Choosing the library

Device binding page, **Work library** panel:

- **Choose cds.lib…** (or **Folder…** for the workspace folder) opens a file dialog; no path is typed.
- The **Library** list shows every library of that `cds.lib` (`INCLUDE` / `SOFTINCLUDE` followed, `UNDEFINE`
  honoured, quoted paths and `$VARS` expanded): design libraries first, then PDK / technology libraries, then the
  Cadence reference libraries.
- Picking a library reads its technology attachment at once from the library files and shows it with the matched PDK;
  the matching registered binding is loaded and locked. A Virtuoso check then runs in the background (**Check with
  Virtuoso** repeats it; with a site `sim_lock_command` the check runs only when you press the button).
- Loading another binding while the lock is on asks first; if you go ahead, the lock is released and the log says so.
- When no registered binding matches, **New PDK: onboard…** starts the onboarding of [NEW_PDK.md](NEW_PDK.md) with the
  workspace preset.

The work library is saved with the project (`work_library`). A site default for new windows may be given in the site
JSON as `"work_library": {"cds_lib": "/path/to/workspace/cds.lib", "library": "MYLIB"}`.

## How the PDK is matched

The match uses **only your registered bindings** ([BINDINGS.md](BINDINGS.md), `launch pdk list`). For each binding the
candidates are, best first:

| Rank | Binding field | Example |
|---|---|---|
| 1 | `technology` (the technology library name, a string or `{"library": ...}`) | `"technology": "my_tech"` |
| 2 | a device library of a role (`roles.*.library`; `analogLib` / `basic` excluded) | `"library": "my_devices"` |
| 3 | `pdk.aliases` | `"aliases": ["my_tech", "My PDK 40"]` |
| 4 | the binding id | `my_pdk` |

Names compare case- and space-insensitively first, then in a loose form (`_`, `-`, spaces and `nm` ignored, at least
four characters). The technology library name counts before the work library's own name. Two bindings at the same best
rank are ambiguous: nothing is locked and you choose.

The shipped fictional binding `demo_a` carries the alias `example_tech`, so a work library attached to a technology
library called `example_tech` locks `demo_a`; `examples/make_work_library.py <new folder>` writes such a fictional
workspace (see the README, CLI for agents). To make your PDK match, add the name of its technology library to
`technology` or `pdk.aliases` of your binding.

## Reading the technology attachment

Two readers, both recorded in the project:

- **Static** (immediate, no Virtuoso): the `techLibName` attribute in the library's `data.dm`; a library with its own
  `tech.db` is its own technology library.
- **Virtuoso** (read-only batch): `techGetTechLibName(ddGetObj(L))`, `techGetTechFile(ddGetObj(L))~>libName` and the
  library's `techLibName` property. Virtuoso is started only through **your native runtime profile**
  (`VCO_STUDIO_NATIVE_PROFILE` or site `native_profile`, see the README "Using with Cadence"). If the site JSON sets
  `sim_lock_command` (an argv prefix, for example `["my-lock", "run", "eda", "--"]`), the batch runs under it and its
  timeout starts only once the lock is held. With a site lock the Studio does not start the check by itself after you
  pick a library (the static reading stands and the log says so); press **Check with Virtuoso**. If the batch fails,
  the static reading stays and the log says why.

## Command line

```sh
./launch worklib libs /path/to/workspace              # libraries of its cds.lib, design libraries first
./launch worklib set project.json --cds-lib /path/to/workspace/cds.lib --library MYLIB
./launch worklib set project.json --cds-lib /path/to/workspace --library MYLIB --no-probe   # static reading only
./launch worklib show project.json                    # stored record, current technology library, PDK match
./launch native export generated/ --cell MYVCO --output native/      # --library defaults to the work library
```

`worklib set` writes the project in place (with a `.bak-<time>` copy, or `--output`) and stores
`work_library: {cds_lib, workspace, library, library_path, tech_library, tech_source, pdk, pdk_match, locked}`; the
project fields `workspace` and `target_library` follow it. A project bound to another PDK is refused unless
`--rebind`; `--no-lock` records the library without locking. When nothing matches, the reply names the next step
(add the name to your binding, or `launch pdk onboard --workspace <workspace>`).

## Flux Studio

With a work library, the EM hand-off package names the library as `design.library` and carries
`ds_handoff.workspace {workspace, cds_lib, library, tech_library, pdk}`. The Studio starts Flux with
`TFGEN_WORKSPACE`, `TFGEN_CDS_LIB` and `TFGEN_LIBRARY` (values you set yourself in the environment win). When site
`tools.flux.lock` is true, Flux starts under the site `sim_lock_command` and the message says that its window may
appear only after it gets a free slot.

**Flux Studio v1.3.1 or later** reads `TFGEN_LIBRARY` and opens that library without asking. Flux Studio v1.3.0 works
with the Studio as before, but does not load the library automatically: choose it in Flux yourself.
