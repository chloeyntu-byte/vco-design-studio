# Class-B — synthetic example schematic pack

A **synthetic** structure pack so that VCO Design Studio runs without any real structure pack installed.
It contains the textbook cross-coupled Class-B LC oscillator in two variants:

- `nmos` — NMOS cross-coupled pair (packaging spec and paper-style drawing included)
- `tail` — NMOS pair with a tail-current device (packaging spec included)

Every value (device sizes, winding losses, the magnet recipe in `magnets.json`) is fictional. Nothing comes from a
real design, a PDK or a paper figure. Use it to learn the pack format (`docs/PACKS.md`) and to try the tools offline.

## Contents

- `topologies/<variant>.json` — structure template and design recipe
- `schematic/<variant>.json` — packaging specs; `schematic/nmos.ui.json` — topology drawing of `nmos`
- `concept.json` — concept overview of the Studio mechanism page
- `magnets.json` — fictional magnet recipes (stock structure of `L_TANK`) for the passive-structure dialog
- `knowledge/structure.md` — structure notes
- `selftest.json` — generator goldens checked by `launch pack verify class_b`

## Commands

```sh
./launch pack info class_b
./launch pack verify class_b
./launch pack export class_b --out ../class_b.zip
```

## License

MIT, see `LICENSE`.
