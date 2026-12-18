# VCO Design Studio v1.3.1

Choose a work library once. The Studio recognizes its PDK and reads the terminal and CDF mappings in the
background when Virtuoso is available. The workspace scan registers other technology libraries for later use.
The command-line equivalent is `launch worklib bind --cds-lib F --library L`.

Model discovery replaces leaked demo includes in older user bindings and keeps timestamped backups. The
Device binding page asks for the PDK model file when discovery turns up none. Designs generated with such a
binding used the example placeholder model: generate them again before trusting any simulation result.

**Generate** writes circuit files and builds native cells in the selected work library when Virtuoso is available.

## v1.3.0

- **Active / Passive split** (`--hierarchy split`, `--no-layout` without a layout): TOP = Active_TOP left,
  Passive_TOP right, per-magnet views on Passive_TOP and the no-layout pre-simulation.
- **Interfaces** for an external layout tool, the optimizer and Flux: `vco.interface.v1` in, run profile, Touchstone,
  segmented fit, DECAP, netlist-post, postcal. The layout generator is a separate tool.
- **Six schematic structure packs**: Class-B, Du, Guo, Hegazi, Lim, Murphy.
- **VCO TB Generator** from Advanced tools: one click in the generator writes schematic, config and maestro of one TB
  cell in your work library. Operating conditions (supply, bias, temperature, default codes) live there now.
- **Tuning array units** show which device parameter scales, with its real name and value, and let you pick another.
- **Ideal passive configuration**: ideal L from the array capacitance at the design frequency, editable L and Q.
- **Cleaner schematics and circuit graph**: pin columns, symmetric CT cells, one bus pin per control word, pins
  joined by net name.

Needs VCO TB Generator v1.2.0 for the TB button. See CHANGELOG.md.
