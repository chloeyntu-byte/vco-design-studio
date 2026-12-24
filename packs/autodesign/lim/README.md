# Lim design recipes

How the automatic design tunes the Lim structures: the strategy of each slot of the design flow with its
parameters, per variant (`recipes/<variant>.json`). The circuit itself is the structure pack `lim`, which
this pack requires.

Variants: inverse_f.

The pack is neutral to the technology. Numbers measured on one PDK are not in it: per-PDK coefficients are in the
site's `data/coefficients.json` (docs/OVERLAY.md); lookup-table fragments, known limits and measured evidence stay in
the private supplement of the structure pack. A coefficient a recipe does carry for the structure as such
(`osc_power.y_rail`, `hb.timeout_scale`) has a `note` beside it that says where the value comes from.

Run `launch pack verify lim.autodesign` to check the pack against the installed structure pack.
