# VCO Design Studio v1.2.3

- **A new PDK from the technology library itself.** If no registered binding declares the technology library your
  work library is attached to, the Studio takes that library as the device library: the device rows are filled from its
  cells (no Virtuoso needed) and a model file found near it is proposed. Check them and click **Resolve terminals and
  CDF**; the binding is saved as a PDK named after the technology library (`~/.vco-design-studio/bindings`) and locked,
  and next time the work library matches it at once.
- **Device binding page reorganised.** Library and PDK detection is folded behind one button with a one-line summary;
  the device bindings stay visible. The duplicate cds.lib path field is gone.

See CHANGELOG.md.
