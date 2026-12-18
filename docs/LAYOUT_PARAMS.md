# Layout parameters

The layout options document selects a design, template, EDA target and parameter values. Emit a starting document
with launch layout options --emit FAMILY VARIANT. Validate it with launch layout options --check FILE. Explicit
command-line values take precedence over the options file. Values with geometry units are in micrometres.
The usable layers, manufacturing grid, device terminal frames and electrical extraction data come from the binding.
Layout commands report effective values, their sources and the applied overrides.
