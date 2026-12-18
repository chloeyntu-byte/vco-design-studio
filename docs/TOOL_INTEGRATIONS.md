# Tool inputs and outputs

See [Integrations](INTEGRATIONS.md) for configuration and [the layout API](LAYOUT_API.md) for layout jobs.
Use the run profile to preserve the generated design identity and chosen template between tools. Native export
uses the split interface, a DECAP receipt and optional Touchstone / segmented-fit inputs. Native netlist-post
uses a verified export receipt. Post-layout calibration reads the extracted deck and explicit code and frequency inputs.
