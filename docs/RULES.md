# Design rules

The rules the design flow checks and the thresholds it uses. They are design-method choices, not physical laws; every number marked "default" is a spec or cell option that a project can change. Method details are in [METHODS.md](METHODS.md), per-technology values in the binding ([NEW_PDK.md](NEW_PDK.md), section "Supply comes from the binding"), passive models in [PASSIVE.md](PASSIVE.md), the schematic contract in [SCHEMATIC.md](SCHEMATIC.md). The design is a typical-corner (TT, 27 C) pre-layout design with a PVT acceptance layer; physical implementation, extraction and signoff use separate layout and verification receipts.

## Supply
- VDD is part of the spec and optional. A spec that states VDD fixes it: no step changes it, candidates at another supply are dropped (and recorded), manual overrides of the supply are refused, and a delivery at another supply is blocked.
- A spec without VDD makes it a design variable. The design starts at the binding's nominal supply and chooses among the binding's `vdd_design` levels (a fixed step; an explicit `vdd_design` range may start below the nominal supply, a derived one starts at the nominal; never above the binding's `vdd_max`, and every level of the quantized grid stays inside the declared range). One rule serves registration and generation: `launch pdk check` reports a `vdd_design.max` above `vdd_max` as missing, and the generator clips the level grid to `vdd_max` (recorded as `clipped`). A binding without `vdd_design` derives the levels from its nominal supply and maximum.
- The PVT conditions scale a design level by their supply offset (H1/H2 -5 %, H3 +5 %, see PVT design points). These are test conditions around a design level, not design levels: a +5 % condition at the top level can sit above `vdd_max`, by design of the corner test.
- For a self-biased core the supply plan predicts, per level, the minimum band-center power that reaches the acceptance gain (with the oscillating-power model when the binding has `calibration.osc_power`, else from the scanned DC power proportional to the core width), starts at the cheapest level and keeps at most `vdd_alternatives` further levels (default 2) as alternatives on a no-start, a power/startup conflict or a short H1 gain. Other structures try the nearest levels above the start, ascending.
- The bank logic supply (`vdd_bank`) is a separate net when the binding declares it; it scales with VDD at every PVT condition.

## Power
Power is the sum of the VDD, bias and active control sources **at the band center** (the adopted code nearest the band center; in autosize the middle evaluated code). Other codes may draw more or less (for example through a per-code bias table that equalizes loop gain); their power is recorded as `p_max_mw`. `spec.power_scope: every_code` restores a per-code limit. Internal power targets used by the search are empirical settings, not acceptance guarantees.

## Startup gain
- Loop gain is gm*Z21 (drain current to gate voltage through the feedback network; for coupled cores it includes the transformer), measured at the DC operating point (METHODS.md, loop gain). Every evaluated code is checked and the minimum governs; missing or invalid gain at any evaluated code fails.
- Where it is read: at the oscillation frequency of the code (its HB frequency). A design point that does not oscillate (a PVT point) has none: its loop gain is read at the tank resonance (Im Z11 = 0 of the complete circuit) that the tank scan finds around the estimated frequency.
- What reads it: the tank scan (Tank Scan Lab through the measure layer), evaluated at the HB frequency for a point that oscillates and at its tank resonance for one that does not. This is the reading the H1 judgement uses. It replaces the two-step loop-gain measurement (DC operating point, then AC with the terminal gm at the evaluation frequency; without oscillation at the Re Z21 peak of its sweep) as the instrument for the same standard: the numbers 3 and 2.5 below do not change with it. At the start-up boundary, where the loop gain of a differential oscillator is 2, the tank scan reads 2.001 and the two-step measurement 2.060 (Lim, envelope growth rate through zero at margin 1.0003). The two agree within 0.3 % at the H1 condition and within 1.7 % at TT on single-type and tail-biased cores (worst: Murphy at the HB frequency of its highest code); on Lim's complementary transformer core the tank scan reads 6-8 % less (oscillating: 6-7 %; an H1 point that does not oscillate: 7.8 %, of which 1.4 % is where it is read and 6.5 % the gm definition), so Lim margins reported with the two-step measurement were that much too high (METHODS.md, the measure layer).
- The cell option `h1_no_osc_gain: z21_peak` reads a point that does not oscillate at the Re Z21 peak of the two-step measurement (`launch loopgain`) instead. Every gain record and every judged H1 line names the instrument.
- Acceptance without PVT points: minimum >= 3 (`gain_min`). Design target 4 (`gain_target`, margin about 2): below it the gain recovery still tries to raise the gain and keeps a candidate only if it ranks better. Excess gain is allowed; it is judged by waveforms, losses and PN/FoM.
- With the PVT design points (default) the acceptance is the H1 loop gain >= 2.5 and replaces the TT minimum. The measured ratio r = H1 / TT lowest-code gain gives the TT-equivalent acceptance 2.5 / r and the design target max(4, 2.5 / r * 4/3), at most 12.
- One gain model serves every structure: loop gain = gm(bias, u) * Z21 with 1/Z21 = G_t*kappa(u) + u*G_d, u the relative total core width, identified from two tank scans. Recovery knobs are bias (bias voltage, a self-biased core's VDD when it is a design variable, the tail code), total width (with legal device geometry) and tank L (with a Q-limit check).

## Swing
Reference scale of the differential peak swing at the stated port: CMOS cores about VDD, single-type (NMOS-only or PMOS-only) cores about 2*VDD. `swing_limit` is a reference scale, not an absolute limit or a reliability result; inspect terminal stress separately. There is no fixed swing acceptance threshold. Swing/limit is recorded for every structure, and low swing triggers the common variant (larger L at the same current, i.e. a larger Rp), judged by measured FoM. `AMP_LOW` is a diagnostic hint only.

## Tuning range
- TR = (f_max - f_min) / ((f_max + f_min) / 2) from measured endpoints. Band coverage needs measured codes at or beyond both band edges.
- The design stage starts the TT TR target above the spec (`tr_design_margin`, default 0.05 absolute; the spec value is kept as `tr_min_spec`). With the PVT points the margin is adaptive: when the PVT band [f_lo(H3), f_hi(H2)] misses the spec, the target is raised by the measured shrink (capacitance spread grows with the bank share), capped at `pvt_tr_max_above_spec`, for at most `pvt_tr_rounds` rounds; every round is recorded.
- An unreachable target ends the raises: when a round's TT TR stays more than `pvt_tr_short_tol` below its target, or its PVT TR is below the previous round's, no further raise is made and later candidates stay below that ceiling. A *degenerate* round (missing PVT band edge, inverted band, collapsed TT TR) is recorded as a defect, ends the raises and sets no ceiling.
- Magnetics: Q is checked at the actual fundamental f0 only. The largest magnetic-mode Q, which for a coupled network already includes the (1+|k|) enhancement, must be <= 30 (a winding coupled with k has Q <= 30/(1+|k|)). Second-harmonic Q is not restricted.

## PVT design points
The design is a TT design; three PVT points are measured at each candidate's final acceptance (not in presize scans):
- **H1**: lowest code (all bank capacitors on), slow corner, 80 C, VDD -5 %; loop gain >= 2.5 (the startup acceptance). With a tail-resistor table, H1 is judged at every evaluated main code (lowest, band center, highest) with each code's tail code; the lowest governs.
  The lowest code must also start at H1: the final verification runs a start-up transient there (test OSC_START), which stands in
  for the loop gain after layout, where the gain cannot be measured.
- **H2**: highest code, slow corner, 80 C, VDD -5 %; gives f_hi.
- **H3**: lowest code, fast corner, -40 C, VDD +5 %; gives f_lo.
- Band: [f_lo(H3), f_hi(H2)] must meet the spec band rule with TR >= spec + `pvt_tr_accept_margin` (default 1 point) and the center within `f_tol`. The bare-spec judgement is recorded as `ok_spec`.
- A condition switches every model section of the binding (active and passive) to the corner and scales VDD and `vdd_bank` by the same percentage. A bias-voltage core is re-biased through a replica of the bias device (the reference current is the TT/27 C design current).
- Code table: at every PVT condition a main code keeps the aux code and tail code that the TT design adopted for it; neither is re-tuned at a corner.
- If H1 stays short after the gain recovery, other supplies are tried only when VDD is a design variable (Supply). `--no-pvt` disables the points and falls back to the TT rules in Startup gain.

## Stopping rule
Stop when the spec is met with qualified evidence, when the solver budget is exhausted, or when two consecutive design moves improve the worst-case metric by less than 0.3 dB. Deliver the best candidate with its gaps (provisional if not frozen). Never claim a global optimum.
- Power stop: after the template presize, a cell ends `infeasible` when the model predicts that the minimum power for the acceptance gain at a centered, TR-solved tank is at least `infeasible_power_ratio` (default 2.0, 0 disables) times the power cap at every supply the flow could try.
- Gain stop: the cell ends `infeasible` when every supply level's gain model is trusted (gm linear in width within 15 %, G_t > 0, G_d >= 0) and the best predicted acceptance-point loop gain at the power target is still below the acceptance after a factor `infeasible_gain_ratio` (default 1.5, 0 disables). A measured stop (the measured best H1 gain at a supply) uses the same idea with a measured ratio. An `infeasible` verdict lists the conditions the acceptance would need.
- Loop guard: step transitions are recorded with a hash of the state the decision depends on. The same transition from the same state twice is a loop without progress: the cell leaves it the way the stage normally ends, a second loop ends the cell design with the kept design, and the event is recorded as `loop_no_progress`. A candidate whose PVT stage hits its budget is not asked for the points again.

### Realize no-start ladder
When HB does not start and the power knob cannot move, realize raises L x1.5 at the same f0. The band-center code is tank-scanned on the current state and on trial states (arrays scaled by c; at most 3 trials, first c from the presize share, then secant steps on the measured capacitance); L takes 1/r with r the measured capacitance ratio of the best trial, so the scanned frequency is held. L does not rise when the arrays cannot pay at least 5 %. At most `realize_ladder_max` steps (default 3); a design reached after a ladder step is accepted only within `ladder_f_tol` (default 3 %) of f0. TR guard: a measured step is refused when the trial's tank-scan TR is below the spec TR (`ladder_tr_floor`; 0 disables); the no-start then stands and the candidate goes the no-start way (gain recovery, supply alternatives). Refusals are recorded as `ladder_refused`.

## Tail resistor array
A structure without a tail/top current source may carry a 3-bit switched resistor array between its core sources and the rail (NMOS sources to VSS; CMOS also PMOS sources to VDD, same code on both sides), without a bypass capacitor. Structures whose current source sets the core current refuse it (Class-B CMOS: the NMOS side only, its PMOS side keeps the top current source). It is off by default: a project without `tail_r` is the original circuit. Construction: binary (segments of 1/2/4 unit resistors, one bypass switch each) by default; thermometer optional.
- Code table: one tail code per main code (`tail_r.table`), chosen from TT and H1 measurements; the same table at every PVT condition.
- Gain recovery: the tail code is a registered bias knob (on by default for structures that declare the attachment; `launch autosize --no-tail-r` disables it; it needs the PVT points). At the evaluated main codes (lowest, band center, highest) the H1 loop gain and the band-center power are measured at tail codes 0 and 7, and a two-point model (P = P0 / (1 + R/R0), H1 of the same form) predicts the other codes.
- Plan: a wider realization (power target x > 1) is planned only when the binding states `calibration.tail_stage` (`exp_width`, `x_max`; docs/BINDINGS.md "Calibration") or the structure pack gives the exponents; without it the stage works on the design as it is (x = 1), uses the square-law form for the array exponent, and the measured tail points decide.
- Objective: meet the band-center power and keep every code's gain. Constraints: every evaluated code's predicted H1 >= need with a reserve above the acceptance (method parameters, tunable: cell `tail_r_gain_margin`, default 3 %, and `tail_r_reserve`, default 5 %), and the band-center power <= `p_frac` x spec (default 1.0; set by the binding `calibration.tail_stage.p_frac` or the cell `tail_r_p_frac`). Among feasible codes each code is chosen on its own: best predicted FoM where a PN model exists, else the largest feasible resistance (least current at the gain reserve).
- Verification: TT HB with PN and loop gain at the evaluated codes, then the PVT points with H1 at every evaluated code; one correction lowers a code whose measured H1 is short.

## Qualification
- A partial freeze carries `qualification=provisional`, inherited by delivery, verification and handoff. A freeze qualifies only the submitted control grid at nominal conditions, with at least one independent convergence check (different HB numerics on the same circuit and controls).
- Measurement harmonics: every delivery measurement uses HB harmonics >= 21 (equal to the hbnoise maxsideband); the design stage uses 7, because design optimization compares relative changes. Design-stage absolute PN/FoM are not delivery results.
- The convergence check uses more harmonics than the original (default max(31, 1.5 x original)); a longer settling time alone is refused as a check. Tolerances: f 0.1 %, P 1 %, PN 0.5 dB at every offset. A grid measured below 21 harmonics that fails the check is flagged `CONVERGENCE_LOW_HARMONICS`; re-measure at the delivery harmonics.

## Code table (LUT) against the design
The calibrated delivery table is selected under the spec and the design's own code rule:
1. the lowest and highest main code keep the design's aux codes (the TT end states);
2. the TT range covers the design's TT range;
3. frequency is strictly monotonic along the main code, in the design's direction;
4. no adjacent step exceeds 1.25 x the design table's largest step (`DESIGN_STEP_FACTOR`), besides the spec `max_step_hz`.
FoM (worst-code four-offset mean, then the mean) ranks only tables that meet 1-4; FoM never buys a shorter band. Without a feasible table the step falls back to the least-violating table and marks it provisional. Freeze judges the same rule and requires the PVT band points H2/H3 to sit on the table's extreme states; otherwise it refuses.

## Delivery testbench
Every code of the delivery testbenches runs at the values the frozen code table gives it: the main code plus the codes that follow it (aux table, tracking register, tail table) and the per-code bias table of a bias-voltage structure. In Maestro the codes are corner variables and the bias is an expression of the main code; in Spectre the delivery netlist sets the main code and the rest follows. A Maestro run uses the delivery measurement numerics (harmonics >= 21, same settling and solver options as the CLI netlists); a point measured below that is compared at its own harmonics and flagged. Comparison tolerances: f 0.5 %, supply power 5 %, PN 1 dB at each offset. A point qualifies with zero solver errors, a readable carrier and PN, and steady-state evidence from its own log.

## Lookup conditions
A lookup table is a user research study, not a product acceptance, and it declares its own conditions:
- the study states its magnetic-model Q, tuning-range threshold, bank resolution, center and power allowances and its scoring objective, and records them with the results; the repository ships no lookup data and no study conditions;
- design measures PN at three main codes (lowest, middle, highest; worst per offset); delivery regresses every main code, because interior worst codes do occur;
- startup acceptance as in Startup gain, with the PVT points by default;
- with a PN spec, every adopted code and constraint is satisfied first, then feasible points are ranked by the declared objective. Research `pass` is not product `spec_pass`.

## Devices
- Every device size is legal for the binding: lengths, widths, finger counts and multipliers stay inside the role's
  `limits` and the fabrication grid; a width beyond the finger limit uses more fingers or a multiplier.
- A bank unit below the capacitor's minimum size becomes a series stack of legal units; beyond the largest stack the
  geometry is illegal and the scale is moved back to the nearest legal value.
- Bank resistor strips keep a bounded aspect (`bank_scaled.strip_aspect_max`, default `STRIP_ASPECT_MAX`; null = no
  limit): the bank may use the multiplier `m` for Q instead of a single long strip.
