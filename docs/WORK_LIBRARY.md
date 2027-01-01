# Work library and PDK lock

A project can bind one **existing library of your Virtuoso workspace** as its *work library*
(`vco_studio/kernel/worklib.py`). Three things follow from it:

1. **PDK lock.** The library is attached to a technology library. That attachment names the PDK, so the project
   binding is locked to the registered binding that declares this technology library.
2. **Native export into the library.** Native builds create the new cells in the work library, so the Library
   Manager of your workspace shows them next to your own cells. A cell the build writes that already exists is
   refused unless you confirm in the Studio or pass `--overwrite`. The Studio asks after every check has passed
   (CDF preflight, master geometry, build script) and lists only the cells the build really writes, not a
   testbench or a model cell of the same prefix. The list covers every cell the build writes, the auxiliary
   cells of the split and model views (`_SNP`, `_SNP_OPEN`, fmp, `_FIT`, `_QM` helpers) included (receipt
   `planned_writes`). Replaced cells are moved to `replaced-cells/` of the run folder, one by one; if a move fails,
   the cells already moved are put back. Each native run records which of these cells exist when it starts
   (`cell-transaction-*.tsv` of the run folder): a cell it then creates belongs to this export. If the build fails,
   only those cells go to `failed-cells/` (while their folder is still the one the build made) and the previous
   cells are restored. A cell of the same name that someone else made meanwhile is left where it is; the receipt
   (`rollback.left_alone`), a warning and `rollback.log` name it, and a replaced cell whose place it takes stays in
   `replaced-cells/`. A cell that appears after the replacement was agreed stops the build before it writes.
   Each verified build records the cells it generated in `.vco-studio-generated.json` of the library. After the
   next successful build, only cells of that record that the new design no longer writes and nothing else uses (for
   example a removed tail array or an `_IND_TANK_SNP` cell whose model view was replaced) are listed in the log, and
   the Studio offers to move them to `removed-cells/` of the runtime folder. Hand-made cells, even when named like
   the design, are never listed; nor is a cell with a `maestro`, `adexl` or `config` view, or one that instantiates
   the top cell (a testbench). Right before the move the library is checked again: a cell another cell's schematic,
   symbol, config or maestro view still names is kept.
   A Virtuoso session that had replaced cells open keeps the previous cellviews in memory (an instance master stays
   loaded after its window is closed): reopened there, a parent schematic shows the old symbol, whose terminals no
   longer match the new schematic pins. The library on disk is consistent (the build checks it, see
   [NATIVE.md](NATIVE.md) "Symbol and schematic consistency"). After a build that replaced cells, the log names the
   reload command for such a session, `load("<run>/native/refresh-virtuoso.il")` in its CIW (receipt
   `virtuoso_refresh`); **File > Refresh...** in the CIW or a new Virtuoso session does the same.
3. **Flux hand-off.** The EM hand-off to Flux Studio names the same workspace, `cds.lib` and library.

**Generate** writes circuit files. With a work library and a working native runtime, it builds cells in the
same run under the site lock and asks before replacing cells. While the window still reads the PDK of the library, Generate
waits for it and then starts by itself. If the native build is skipped, the status bar
gives the reason. The CLI `launch native export --library ...` can select its own target.

## Choosing the library

Device binding page, **Work library** panel:

- **Choose cds.lib…** (or **Folder…** for the workspace folder) opens a file dialog; no path is typed.
- The **Library** list shows every library of that `cds.lib` (`INCLUDE` / `SOFTINCLUDE` followed, `UNDEFINE`
  honoured, quoted paths and `$VARS` expanded): design libraries first, then PDK / technology libraries, then the
  Cadence reference libraries.
- Picking a library reads its technology attachment immediately. The Studio loads and locks the matched PDK.
  Virtuoso checks the attachment in the background when available. **Re-check with Virtuoso** repeats the check.
- Loading a mapping also starts a background scan. Libraries with `tech.db` or referenced by a design library's
  `techLibName` are seeded from their device cells and model files. Automatic bindings are stored in
  `~/.vco-design-studio/bindings` (or `VCO_USER_BINDINGS`), marked with pending CDF. First use reads and caches
  CDF when Virtuoso is available. Existing bindings and user edits are preserved.
- Once the PDK is locked, the Studio discovers the libraries and cells of the workspace in the background (a
  read-only Virtuoso batch, no busy state) and fills the device rows' library and cell lists; nothing to click. The
  result is cached per PDK and `cds.lib` in `~/.vco-design-studio/device-discovery/` (`VCO_USER_STATE`), so later
  windows, and a reopened project whose PDK is locked, use it at once. The cache holds while the effective library
  mapping is unchanged (`cds.lib`, every file of its INCLUDE chain and the libraries they resolve to); an edit of
  any of them discovers again. **Re-discover devices of the workspace** (folded **Library and PDK detection**) runs
  it again, for example after adding cells to a library; clicks while it runs attach to the running discovery. The
  wait for the site `sim_lock_command` is bounded, and closing the window stops the discovery and its Virtuoso
  child. A failed discovery is a log line; the rows keep the technology library's own cells.
- The work-library summary and status bar show progress and review items. A file picker opens for missing models.
  The folded **Registered PDK** chooser can override the match after confirmation.

The work library is saved with the project (`work_library`). A project without that record (written by the command
line or an earlier version) uses the library its `workspace` and `target_library` name; when it names none, the library
already selected in the window stays. Neither applies when the PDK of the library differs from the project's devices. A site default for new windows may be given in the site
JSON as `"work_library": {"cds_lib": "/path/to/workspace/cds.lib", "library": "MYLIB"}`.

## How the PDK is matched

The match searches the PDK registry ([BINDINGS.md](BINDINGS.md), `launch pdk list`). For each binding the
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
  timeout starts once the lock is held. A `{library}` placeholder in it (for example `"lib:{library}"`) becomes
  the selected work library in every native call: the build, CDF probes, device discovery, the Flux launch and the
  TB Generator request, so they serialize on the same lock. If the batch fails, the Studio uses the static attachment and records
  the tool error in the log.

## Command line

```sh
./launch worklib bind --cds-lib /path/to/workspace/cds.lib --library MYLIB
./launch worklib libs /path/to/workspace              # libraries of its cds.lib, design libraries first
./launch worklib set project.json --cds-lib /path/to/workspace/cds.lib --library MYLIB
./launch worklib set project.json --cds-lib /path/to/workspace --library MYLIB --no-probe   # static reading only
./launch worklib show project.json                    # stored record, current technology library, PDK match
./launch native export generated/ --cell MYVCO --output native/      # --library defaults to the work library
```

`worklib bind` recognizes the library and registers its PDK in one command. The JSON reply includes the binding
path, the lock and any pending review. Pass `--no-probe` for static registration. If models cannot be discovered,
set `model_includes` in the binding.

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
