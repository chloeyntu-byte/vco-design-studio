# Scope of calculations

The shared graph drives netlist generation, native scripts and the circuit viewer. Scaling and overrides are applied before declared-domain validation. Fixed reference capacitors retain the generator's protection rule. Each generated circuit has a hash-bound manifest; controls and solver settings are recorded separately from physical identity.

Startup initial conditions follow the selected mode and current bias for the supported topology templates. Generation alone does not prove startup. DC loop gain, periodic convergence, transient startup, noise, tuning coverage and PVT each require their own measurements.

Evidence comparison requires recorded conditions and source hashes. Empty evidence is unknown. Independent convergence must change actual solver settings while retaining circuit and adopted controls. Never mix conditions or physical identities to claim a tuning band.

The built-in nominal freeze gate checks the largest standalone magnetic-mode Q at the actual fundamental f0 in (0, 30]. For coupled networks this already includes coupling enhancement; do not apply a second enhancement factor. This implementation limit is not a technology design rule. Second-harmonic Q is not restricted by that gate.

Phase-noise offsets supported by the workflow are 10 kHz, 100 kHz, 1 MHz and 10 MHz. The positive FoM convention is `-PN + 20*log10(f0/offset) - 10*log10(power_mW)`. Tuning range is `(fmax-fmin)/((fmax+fmin)/2)`. Power includes supply, bias and active controls, with the maximum taken over adopted states. Set supply and temperature from user model data; template defaults are not process recommendations.

Startup gain is measured at the drain port. A single cross-coupled pair targets roughly gm_single*Rp_diff=4 (negative-conductance margin about 2); complementary/multiple-core cases must use the measured port margin. Check the lowest-gain adopted code. Differential peak swing screens depend on core type (approximately VDD for complementary cores, 2*VDD for single-polarity cores); these are diagnosis heuristics, not reliability limits.

## Layout estimate

The pre-layout netlist has no wiring. The part that takes tuning range is the wiring over the switches of the capacitor array: it adds capacitance to the nodes between the unit capacitors and the switch and counts only while the unit is off. `vco_studio/autodesign/layout_estimate.py` predicts the frequency after layout of every state that was measured before layout, and the design stage judges that band ([RULES.md](RULES.md), Tuning range).

Both sources are the same table of two-terminal elements between nets of the design (`vco_studio/measure/elements.py`: names of the schematic, F or Ohm, optionally a value that follows the width or the finger count of one device):

- **General estimate** (first design): per side of every array switch, per um of its width W, with e = 3.9 e0 = 0.0345 fF/um: 3 e to the gate (2 e when the design is generated with the pre-layout model options of its PDK, [NEW_PDK.md](NEW_PDK.md) section 7: its netlist then counts the contacts against the gate itself), 1.5 e to ground, and 3 e x 3 / (L / Lmin + 2) across. No technology data and no fit: an order of magnitude. No wiring of the tank, every unit at the core end of the inductor.
- **Layout context** (`ic.layout_context.v1`, `run --layout-context FILE`): `structure`, `pdk`, `elements[]` and the optional `includes[]` and `tank`. It replaces the general estimate. Its values are evaluated at the switch sizes of the design at hand, so another switch gets another parasitic. Capacitance on the tank nodes counts at the cell, module or device its node name points into. `tank` has the contact points (`net`, `slot`, `bit`) and the differential inductance matrix `l_diff_h` between them; without it everything is at the core end. Resistors, and capacitors that couple an inner node to the tank or to another unit, are left out and named in the record; so are devices other than the array switches whose size is far from the one the elements were taken at.

Calculation: the tank scan of the cell gives the inductance and the capacitance of the array at its two end codes; another sizing follows its knobs. An inner-node element is in series with the unit capacitors, gates, supplies, bias and control nets are at rest. The capacitance that the measured frequency means, less the array in that state, stays at the core. The frequency after layout is the lowest root of det(I - w^2 L C) = 0 over the contact points, unit by unit for any code. At a process corner the array is taken to change like the whole tank.

`includes: ["contact_gate"]` says that the elements hold the capacitance between the contacts of a transistor and its gate. The pre-layout model options of a PDK add the same capacitance, so a new design with such a file has `pre_layout_models` off; every other new design of that PDK has them on. The two settings are independent: without the layout estimate the options stay on. When a design still has both, the record says how much is counted twice at most.

`step layout --task T --post RESULTS.csv` puts the estimate of a finished design beside the frequencies measured after layout. Nothing is written back.
