# VCO Design Studio v1.2.4

- **Devices per circuit module.** The gm core, the main capacitor array (switch, capacitor, bias resistor) and the aux
  array each get their own device rows; the aux array uses the main array's devices until you separate it. The
  inductor is always the ideal analogLib inductor (structures come from **Passive structures…**), and so are ideal
  capacitors and resistors. A MOS row's Vt list switches the cell to another threshold-voltage tier that exists in your
  library.
- **Better first guess for a new PDK.** RF devices for the gm core, the lvt tier for the array switch, 3-terminal
  capacitors and resistors first, never a 6-terminal MOS. The rules are generic name patterns, no vendor names.
- **3-terminal capacitors and resistors.** The substrate pin is wired to the ground of the cell the device is in, in
  the netlist (when the device model has that terminal), the native schematic and the CDL.
- **MOS with extra terminals** are never wired silently: the Studio asks before using them.
- **Existing bindings are unchanged**: a binding with only global roles generates exactly the same files and hashes.
- Without a native runtime profile, the `virtuoso` on your `PATH` (or under `$CDSHOME`) is used.

See CHANGELOG.md.
