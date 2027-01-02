# VCO Design Studio v1.5.0

**Please update if you use a structure with an auxiliary array** (the Hegazi, Murphy and Lim packs).

- **Fixed: the setting of the auxiliary code was lost.** When a project was opened in the window of 1.4.1 or earlier and then
  saved or generated again, the follow setting of its auxiliary array (`track`, `offset`, `split` under `registers` > `aux`) was
  dropped. The design id did not show it. What that means depends on the structure:

  *Hegazi and Murphy* are affected only if the original project has `track`, that is, if its auxiliary array was set to follow
  the main array. The lost setting leaves the circuit and the code of the project as they were, but at every other main code the
  auxiliary code stands still. Results at the main code of the project stay valid. Repeat what was simulated at other main codes:
  tuning range, code tables, bias tables.

  *Lim* is affected only if the original project has an `offset` other than 0. The two arrays still follow each other, because the
  structure couples them, but without the offset the auxiliary code is another one **at every main code, the one of the project
  included**. Repeat all results of the design.

  *How to check a design:* compare `registers` > `aux` in its `project.json` with the project it came from. Without the original,
  check whether the auxiliary code was meant to follow, or to have an offset.
  *What to do:* open the original project in 1.5.0 and generate again. Or put back exactly the fields the original has, with its
  values. Hegazi and Murphy:
  `./launch project-edit --project P --out O --set aux.track=<track> --set aux.offset=<offset> --set aux.split=<split>`;
  Lim, the offset only: `./launch project-edit --project P --out O --set aux.offset=<offset>`.
- **Three defaults changed.** `to-layout` only writes files; `--launch` opens Layout RCopt as before. The layout hand-off asks for
  DRC and, with magnets, for the capacitance under the coil legs (`--no-drc`, `--no-leg-caps`). Without a work library the
  window does not start Virtuoso by itself to read device values: press **Read device values from the PDK**.
- **Windows in Chinese or English:** `"ui": {"language": "zh"}` in the site profile.
- **A frozen design stays frozen** when its task folder is copied or moved: the evidence is found by the design id.
- An opened project is saved as it was, with its own words, order and digits.

The structure packs are unchanged (1.1.1); there is nothing to download again.
Pairs with Flux Studio 1.5.1, VCO TB Generator 1.10.0, VCO Layout Generator 2.1.0, rc-annot 2.6.0 and Layout RCopt 1.2.0.
See CHANGELOG.md.

## 中文说明

**用到带辅助阵列的结构（Hegazi、Murphy、Lim）时请更新。**

- **修复：辅助码的设置会丢。** 在 1.4.1 及更早版本的窗口里打开工程，再保存或重新生成，辅助阵列的跟随设置
  （`registers` 下 `aux` 的 `track`、`offset`、`split`）会丢，设计编号也看不出差别。影响按结构不同：

  *Hegazi 和 Murphy：* 只有原工程设了 `track`（辅助阵列跟随主阵列）才受影响。丢失后，电路和工程当前码不变，但换到其他主码时
  辅助码不动。当前主码上的结果仍然有效；在其他主码上仿过的（调谐范围、码表、偏置表）要重做。

  *Lim：* 只有原工程设了不为 0 的 `offset` 才受影响。两组阵列由结构绑定，仍会跟随，但少了偏移，**每个主码上的辅助码都不对，
  包括工程当前的主码**。这个设计的结果要全部重做。

  *怎么自查：* 对比设计的 `project.json` 和它来自的原工程，看 `registers` 下的 `aux`。找不到原工程时，请确认辅助码本来是否要跟随、
  是否带偏移。
  *怎么处理：* 用 1.5.0 打开原工程重新生成；或只补回原工程里有的那几项，数值照原工程填。Hegazi、Murphy：
  `./launch project-edit --project P --out O --set aux.track=<track> --set aux.offset=<offset> --set aux.split=<split>`；
  Lim 只补偏移：`./launch project-edit --project P --out O --set aux.offset=<offset>`。
- **三处缺省变了。** `to-layout` 只写文件，要同时打开 Layout RCopt 请加 `--launch`。交接给版图时缺省要求跑 DRC，有磁件时还抽取线圈腿下的电容
  （`--no-drc`、`--no-leg-caps` 可关）。没有选定工作库时，窗口不再自动启动 Virtuoso 读器件值，需要时按 **Read device values from the PDK**。
- **窗口可选中文或英文：** 在站点配置里写 `"ui": {"language": "zh"}`。
- **冻结的设计**在任务目录复制或移动后仍是冻结状态，证据按设计编号查找。
- 打开的工程按原样写回，键名、顺序和数字位数都不变。

结构包没有变化（1.1.1），不用重新下载。
配套版本：Flux Studio 1.5.1、VCO TB Generator 1.10.0、VCO Layout Generator 2.1.0、rc-annot 2.6.0、Layout RCopt 1.2.0。

# VCO Design Studio v1.4.1

Fixes in the window for the way from a project to its schematics and its layout, and a security fix.

- **Security:** a structure pack zip with irregular file names is refused. Earlier versions could write files of such a zip
  outside the pack folder. Please update.
- **Opening a project keeps the work library.** A project without a stored work library took away the library the window had
  recognized, and **Generate** then wrote circuit files only.
- **Generate while the work library is being recognized** waits and starts by itself. Before, the click did nothing. Other
  actions say which task is running.
- A native build that was skipped is shown as a warning, not as done.
- **Design hand-off** is cleared when another project is opened, and has switches for DRC and for the capacitance under the coil
  legs in the layout flow (`./launch to-layout --drc --leg-caps`).
- **Structure packs 1.1.1:** neutral notes and no metal names in the magnet recipes; Flux Studio takes the metals from the
  technology. Circuits and design recipes are unchanged. The README says where to get the packs.

Pairs with VCO TB Generator 1.10.0 and Flux Studio 1.5.0. See CHANGELOG.md.

# VCO Design Studio v1.4.0

From a structure to a simulated design with its EM model, in one window.

- **Whole Passive_TOP EM:** **Passive structures…** takes the interface and `.sNp` of Flux Studio, and **Generate** builds the
  native views with it. Generate with ideal magnets first and take the EM result later in the same window.
- **EM views and corners reach the testbench:** VCO TB Generator opens with the view of each cell and one corner per code of
  the bias table.
- **Opening a project no longer changes its circuit;** the window and `./launch generate` give the same circuit.
- **Structures are packs:** the repository ships Class-B; every other structure is a separate pack. The program is the same with
  and without them, and says which pack a project needs.
- **Active_TOP / Passive_TOP split** for every structure.
- **Optional modules:** fixed capacitors, DECAP and the tail resistor array (1 to 5 bits) can be taken out or put in.
- **Device binding:** FinFET sizes by fins, separate devices and sizes for the inverters of logic circuits.
- **`./measure stability`** looks for unwanted high-frequency modes up to 90 GHz; an oscillation far from the target no longer
  passes the start-up test.
- **Pins that lost their connection** in the library are found and restored before the TB Generator opens.
- A Virtuoso that hangs at its start is started again.

Pairs with VCO TB Generator 1.10.0 and Flux Studio 1.5.0. See CHANGELOG.md.

# VCO Design Studio v1.3.8

Interfaces for the separate layout tool and the toolchain contract v1.5; nothing changes in generated designs.

- **`packaged.json`** (ds.packaged.v1) next to every generated design and optimizer profile: packaged graph, module
  and naming tables, the Active / Passive split view, control ports and bit aliases (`launch schematic packaged` adds it
  to an existing design); **`launch schematic cdl --hierarchy split`**.
- **Tool contract v1.5**: `launch describe --json` lists the commands with their inputs and outputs and probes the
  optional tools; native export and postcal write `status.json` (heartbeat, cancel); exit code 3 means cancelled only;
  external commands can be wrapped with `--command-wrapper` / `VCO_COMMAND_WRAPPER`.
- **Cross-tool rules are warnings**: EM freshness (`em_status` in the receipt), magnet selection vs interface,
  CDF preflight infrastructure (`--no-cdf-preflight`), stale / unknown EM in the n-port pre-simulation.
- `to-layout` writes design facts only; the magnetic-model tool is asked for its capabilities (`info --json`) instead
  of being inspected; active-cells.json has a schema; the Flux hand-off says `geometry: none`.
- **Shared toolchain library** vco-shared 0.1.1 vendored (`_vendor/vco_shared`): interface hashing and naming,
  cds.lib parsing (Virtuoso rules: `#` and `--` only as whole words, SOFTDEFINE), Touchstone passivity.
- Optional generator keys for column-style capacitor units and a gm source decoupling capacitor (off by default).
- **MCO variable profile**: every native export writes `mco-variables.json` (ds.mco_variables.v1) for the circuit
  optimizer.

Pairs with VCO TB Generator 1.2.2 and Flux Studio 1.3.3. See CHANGELOG.md.

# VCO Design Studio v1.3.7

- **Devices discovered by themselves** after the work library locks the PDK (also when a project is reopened); the
  cache follows the cds.lib and its INCLUDE chain; one background worker per PDK, cancelled and reaped on exit.
- **Symbol and schematic always agree.** Every native build reads back each generated cell: symbol terminals match
  the schematic pins (name, direction, bus width), every required view exists, every instance terminal is connected,
  config bindings are as generated; a mismatch fails the build and restores the library. If a Virtuoso session has the
  old cells open, load the generated `refresh-virtuoso.il` in the CIW (the Studio prints the command).
- **Safe regeneration.** Every cell and view a build writes — including split and model-view auxiliary cells — is
  listed and confirmed before writing, backed up, and restored on failure; a rollback only moves cells this build
  wrote.
- **Tidier schematics**: Active_TOP on one centre axis, fixed capacitors horizontal with their pins left and right,
  tail resistor arrays as MSB-to-LSB columns (tap on top, resistor in the middle, switch at the bottom).

Pairs with VCO TB Generator 1.2.2 and Flux Studio 1.3.3. See CHANGELOG.md.

# VCO Design Studio v1.3.6

- **Schematic connectivity fixed** for 3-terminal PDK resistors in the switched-capacitor unit (their bulk terminal
  was left unwired: "VSS is split into … pieces"), extra MOS terminals and pin escapes; a node can no longer share
  the base name of a control bus. Checked for every structure × tail resistor × 2/3-terminal passives.
- **Hand off to Flux** reports why Flux did not open (command, exit code, Flux's error and log tail) instead of
  claiming success; relative design paths and version-sorted Flux folders fixed.
- **PDK values the design does not scale** (e.g. a MOS length the PDK only allows at its own value) are adopted
  quietly (info line only); changes to scaling parameters still warn.
- **Design tab**: collapsible circuit modules (all collapsed by default, each header shows its key numbers: W/L,
  C_LSB · C_total, R_LSB · R_total, L · Q); each bound device has a **Settings…** dialog with all its CDF parameters,
  the PDK callback results and the first / second scaling parameters — binary scaling changes only those two, every
  other parameter comes from the dialog (`device_parameters` in the project). The tail resistor's ideal value field
  is gone (PDK devices are used).

Pairs with VCO TB Generator 1.2.2 and Flux Studio 1.3.3. See CHANGELOG.md.

# VCO Design Studio v1.3.5

- **PDK model found by itself** in larger model trees (`models/<date>/spectre/toplevel.scs`): Spectre folders and the
  newest dated folder first, entry files that only include sectioned decks are accepted; a model file you pick once is
  remembered per PDK.
- **PDK callbacks never block.** When the PDK changes or clamps a value (e.g. a MOS length the device only allows at
  36n), generation and the native export continue with the PDK's value and show a warning; the receipt keeps
  requested vs actual and the bit-weight error, and you can adopt the values into the project.
- **Tail resistor array for Class-B** nmos and cmos; the Topology tab draws the tail array; its resistor and switch use
  your PDK devices with first / second scaling parameters and PDK values, like the capacitor arrays.
- Clean numbers (`60n`) in CDF values and the array rows.

Pairs with VCO TB Generator 1.2.2 and Flux Studio 1.3.3. See CHANGELOG.md.

# VCO Design Studio v1.3.4

- **Callback-derived totals.** Devices whose CDF netlists a total (fingers x finger width, m x array counts) are
  sized by the per-unit field; the netlist carries the product. Resolve keeps your confirmed mappings, fin rules,
  limits, override file and separate aux / tail devices, with one source per Spectre field.
- **Second sizing parameter, robust.** Capacitor counts can be the second parameter; splits land on the
  manufacturing grid and keep every bit exact; only verified PDK limits are stored.
- **Tail resistor array** checkbox in Tuning controls (structures with a tail attach point) and
  `project-edit --set tail_r=...`.
- **Passive structures without geometry.** The dialog keeps structure, port layout, PGS / ring and centre taps;
  sizes are set in Flux, and the Flux hand-off carries no geometry. EM import reads the file's port names, refuses
  contradicting declarations and keeps a run with floating shield grounds for reference only.
- **VDC pin only where a bias is used** (tail / top current source, gate bias); **positive FoM** in Measure HB.
- **Safer work-library writes.** The Studio asks only after every check and only for the cells it writes; a failed
  build restores the library; unused cells of the previous generation are offered for removal after a re-check.
- Finds VCO TB Generator in versioned sibling folders, `{library}` in the site lock everywhere, wheel-safe
  comboboxes, run products under the runtime folder, SIGTERM closes the Studio.

Pairs with VCO TB Generator 1.2.2 and Flux Studio 1.3.3. See CHANGELOG.md.

# VCO Design Studio v1.3.3

- **Second tuning-array scaling parameter.** The Design page offers mapped count parameters for the main,
  auxiliary and tail arrays. A known PDK limit triggers the smallest legal split and the affected bits show
  both values. The native export verifies the requests against CDF readback and saves learned limits in
  `resolved-binding.json`.
- **Tail resistor codes.** Each code now reports the resistance of its selected series segments. A
  length-limited resistor can use a series split to preserve its bit weight.

Pairs with VCO TB Generator 1.2.1. See CHANGELOG.md.

# VCO Design Studio v1.3.2

- **Real R/C values after changing parameters.** The native export now runs the PDK's CDF callbacks (as the
  Virtuoso edit form does), so capacitance and resistance fields follow the written geometry. Requested vs actual
  values are recorded; when the PDK clamps a parameter to its limits the Studio says so and can adopt the value.
- **PDK value probe.** The Design page asks Virtuoso in the background for the PDK's own capacitor LSB, all-on
  capacitance and tail resistor values (cached); estimates are shown, marked as such, until it answers.
- **Tail resistor array** (shown only when the project uses it): its own switch and resistor devices, editable
  bit-zero sizing and per-bit scaling parameter, resistor LSB and the resistance of every code.

Pairs with VCO TB Generator 1.2.1. See CHANGELOG.md.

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
