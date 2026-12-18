# VCO Design Studio v1.2.2

A small usability release on top of v1.2.1.

- **Workspace found by itself**: the Studio looks for `cds.lib`, `cds.lib.<x>` or `cds_<x>.lib` in the folder holding
  the Studio folder, in the Studio folder and in the current directory, and loads it; you pick the file only when none
  is found. The file dialog accepts the same names.
- **No blocking on other people's files**: an INCLUDEd library mapping you may not read (or that is missing) is
  skipped with a note; only the work library you choose has to be readable.
- **Device binding folded**: all device-binding settings are behind the **Device binding settings** button.

Needs Flux Studio v1.3.2 or later for the same behaviour on the Flux side (v1.3.1 still works). See CHANGELOG.md.
