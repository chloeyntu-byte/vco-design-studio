# Layout API

Use launch layout api --help to inspect the file-based job commands. Python callers create a vco_studio.layout.api.session
from a generated design directory. The session receives a template, a new working directory, an optional interface,
passive structure overrides and a user tool profile. Layout receipts carry built cells, verification stages,
tool revisions and content identities.

The split interface has active, passive and top_assembly sections. Connection points carry names, parent nets,
port sides, layer and bounds. Active records leg constraints. Passive records magnet geometry and an ordered
Touchstone port list. Top assembly records the top-level stitches and rings. Each section carries its own hash.

Pass the file to native export --interface for the schematic side, or to layout ring for assembly with supplied
Passive geometry. Identity checks cover the generated graph, Active dependencies and frozen models before reuse.
