[English](README.md)

# VCO Design Studio

面向工程师与 Agent 的 LC VCO 结构浏览和电路生成工作台。

> **先去体验结构：** 在 [VCO 结构实验室](https://rf-fieldwork.com/vco-lab/) 里对照五种结构、亲手调参。

![VCO Design Studio](docs/screenshots/example.png)

## 在线体验全部结构：VCO 结构实验室

**在浏览器里对照五种结构、亲手调参，不用安装，也不需要 Cadence：**
**https://rf-fieldwork.com/vco-lab/**

实验室给每种结构放了一个设计在调参台上，背后是 400 多次谐波平衡 + 相噪仿真（65 nm CMOS，电感 Q = 20）。每种结构只给它真实存在的旋钮。

[![调参台：电路图、旋钮、读数和六张实时图表](docs/screenshots/lab-bench.png)](https://rf-fieldwork.com/vco-lab/)

- **点电路图上的元件**（按论文画法，并和仿真网表逐个端口核对过）就能选中它的旋钮：4-bit 电容阵列、源节点电容、尾电感、变压器耦合、漏/栅端阵列、头部网络、跨接电容、电源。
- **实时看效果**：相噪谱，10 kHz / 100 kHz / 1 MHz 的 FoM，对齐地图（码 × 旋钮），一次峰和二次峰随频率的对齐。每个读数都标明是仿真点还是插值。
- **调参挑战**带"展示答案"，还有六个设计的横向比较，以及 5 / 10 / 20 GHz 各指标下的性能摸底。

| 六种结构，一个调参台 | 一个旋钮在各个码上的作用 |
|---|---|
| [![六种结构](docs/screenshots/lab-structures.png)](https://rf-fieldwork.com/vco-lab/) | [![FoM 随旋钮、对齐地图、一次/二次峰](docs/screenshots/lab-charts.png)](https://rf-fieldwork.com/vco-lab/) |
| **六个设计放在一起比** | **哪种结构适合哪个指标** |
| [![横向比较](docs/screenshots/lab-compare.png)](https://rf-fieldwork.com/vco-lab/) | [![性能摸底](docs/screenshots/lab-survey.png)](https://rf-fieldwork.com/vco-lab/) |

手机上也能用：

<img src="docs/screenshots/lab-phone.png" alt="手机上的 VCO 结构实验室" width="300">

## 功能

- 从已安装的**结构包**浏览 LC VCO 结构：论文画法的拓扑图；按封装层级逐个 cell 画出的**电路图**（每个网络都是一条实际连线，信息面板给出对应的 PDK 器件和网表实际写出的每个参数）；以及器件 / 连接表。结构包用 `launch pack ...` 或 **Structure packs** 对话框安装、校验、导出和移除；仓库自带一个合成的 Class-B 示例包。
- 以**器件绑定**注册 PDK：供电电平取自绑定，设计身份与文件路径无关；`launch pdk check` 列出绑定在网表、可制造几何、原生导出、LVS 源网表上还缺什么。新 PDK 可用 `launch pdk onboard` 从 Virtuoso 工作区接入，器件参数按 CDF（参数名、提示文字、单位）**自动识别**；FinFET 器件的 fin 数和 finger 数分开处理。
- 把项目绑定到 Virtuoso 工作区中的一个**工作库**：按它挂接的工艺库锁定对应的已注册 PDK，原生构建把新 cell 直接写进这个库，交给 Flux 时一并带上（`launch worklib ...`）。
- 在 **Passive structures…** 对话框或用 `launch passive ...` 为每个电感、变压器 cell 选择**磁件结构**（需要 Flux Studio v1.3.0 及以上；找不到时保留结构包默认值，见可选集成）。中心抽头由拓扑决定；只有带屏蔽地（PGS）或地环时磁件 cell 才有 GND 脚。
- 为每个磁件选择**前仿模型**：理想、快速模型、导入的 EM Touchstone 或其分段腿拟合，并带进网表和原生原理图视图（`--magnet-views`）。几何与设计不一致只给警告，确认后可以启用。
- 从统一电气图生成 Spectre 电路、测试台和不可变清单；导出原生 OA 构建脚本，把每个设计封装成可复用的层级并画好 symbol，封装后的网表与电气图逐器件核对一致。
- 通过 CLI 驱动有预算的设计流程、证据检查和资格验证阶段；`skills/` 提供九份 Agent 工作流说明。

| 电路图与信息面板 | 工作库与 PDK 锁定 |
|---|---|
| ![电路图](docs/screenshots/graph.png) | ![工作库](docs/screenshots/worklib.png) |
| **结构包** | **无源结构**（截图用的是替身结构库） |
| ![结构包对话框](docs/screenshots/packs.png) | ![无源结构对话框](docs/screenshots/passive.png) |

## 环境要求

需要 **Python 3.11+**、桌面界面所需的 **Tk 8.6** 和 NumPy。应用本身要求 Python 3.11+ 和 Tk 8.6（内置的 RF-FIELDWORK 主题单独可在更旧版本上运行，应用不行）。无需其他 GUI 框架。已测试平台为 Linux。

结构包管理、结构浏览、电路图、用结构包默认值的无源结构选择、按库文件选择工作库和示例生成都不需要 Cadence 或 Flux。结构库和 Flux 交接需要 Flux Studio v1.3.0 及以上；要把工作库传给 Flux（`TFGEN_LIBRARY`）需要 Flux Studio v1.3.1 及以上。原生器件发现、构建及真实仿真需要用户自己的兼容 Cadence/Spectre 安装、器件库、模型和许可环境。Flux Studio、磁件拟合工具、Tank Scan Lab、Z11 和外部电路优化器都是可选外部工具，在 site 配置中单独指定，仓库不附带。

## 安装与快速开始

下载或克隆仓库后执行：

```sh
python3.11 -m pip install -r requirements.txt
export VCO_STUDIO_PYTHON="$(command -v python3.11)"
./launch pack list
./launch pdk list
./launch gui --runtime ../vco-runtime
```

点击 **Load example** 查看拓扑图和电路图，再点击 **Generate circuit files**。程序会在所选运行目录下创建电路文件，不启动仿真。示例中的器件名和尺寸为虚构数据；占位 include 不定义可工作的半导体模型。

也可使用 CLI：

```sh
./launch project class_b --variant nmos --binding demo_a --output ../example-project.json
./launch generate ../example-project.json --output ../example-generated
./launch pack verify class_b
```

自带的结构包 `packs/schematic/class_b/`（变体 `nmos`、`tail`）和绑定 `data/pdk_bindings/demo_a.json` 都是**合成的**：所有数值均为虚构，不来自任何真实设计或 PDK。比较须使用用户自己的测量。

输出目录须为新目录或空目录，运行产物须与程序目录分离。

## 界面导览

窗口由页眉（全局操作 **Structure packs**、**Passive structures…**、**Open project**、**Save project**）、结构家族按钮行、
左侧设置面板和右侧四个页面组成，详见 [docs/UI.md](docs/UI.md)。界面文字为英文。

- **左侧 Design 页**：拓扑变体、工作点、调谐码、调谐阵列构造和输出目标。主操作是 **Generate circuit files**，
  **Build in native workspace** 执行原生构建。
- **左侧 Device binding 页**：库与 PDK 识别（工作库、已注册 PDK、器件发现）收在 **Library and PDK detection** 按钮里，
  平时只显示一行摘要；按电路模块分组的器件行、模型文件和 **Device parameter mapping** 器件参数映射表直接显示。
- **Topology**（第一页；新选的结构停在这里）：按论文画法画出的变体，标注就是原理图实例路径。**Structure notes…**
  按钮以排好版的对话框显示机理、校准、参考数据的条件和来源。
- **Circuit graph**（电路图）：每次显示封装层级中的一个 cell（层级下拉、**Up**、双击模块进入）。每个网络都是一条实际
  连线；卡片写实例名和对应的 PDK 器件（理想器件写 analogLib，磁件写 Flux 结构和前仿模型档位）。点击器件，右侧
  **Details** 面板给出层级路径、PDK 库 / cell / view、端子 -> 网络，以及每个参数的 CDF 名和网表名。改输入后草稿自动
  重画；生成后显示已生成的设计。
- **Devices and nets**（器件 / 连接表）：整个层级的树表，双击一行在电路图中打开。
- **Advanced tools (optional)**（高级工具）：默认折叠；生成电路不需要操作这里（测试台随 Generate 一起写出）。下方的
  结果 / 回执框始终可见。

| 器件 / 连接表 | 高级工具（折叠） | 结构说明 |
|---|---|---|
| ![器件 / 连接表](docs/screenshots/devices.png) | ![高级工具](docs/screenshots/tools.png) | ![结构说明](docs/screenshots/notes.png) |

## 配合 Cadence 使用

为你的 PDK 写一个绑定（以 `data/pdk_bindings/demo_a.json` 为起点，或对 Virtuoso 工作区运行 `launch pdk onboard --workspace /path/to/workspace`），放进 site JSON 的 `binding_dirs` 所列目录或 `$VCO_BINDINGS_PATH`。`launch pdk check <id>` 列出缺少的能力。详见[接入新 PDK](docs/NEW_PDK.md)和[器件绑定配置](docs/BINDINGS.md)。

用 `VCO_STUDIO_NATIVE_PROFILE`（或 site JSON 的 `native_profile`）指定用户 JSON，其中填写 `virtuoso`，按需填写 `ocean`、`environment_script` 和 `runtime_root`；用 `pdk_workspaces` 把每个 PDK 对应到一个工作区。真实仿真使用 `VCO_SPECTRE`，可选 `VCO_CADENCE_ENV`。`VCO_SITE` 指向 site JSON，中性格式见 `examples/site.example.json`。仓库不附机器 profile 或工艺包。

真实结构包放进 `packs_dirs` 或 `$VCO_PACKS_PATH` 所列目录（`launch pack install <zip|目录>`），见[结构包](docs/PACKS.md)。Flux Studio 通过 `$VCO_FLUX_PATH` 或 `tools.flux` 找到，见[无源结构](docs/PASSIVE.md)。

## 工作库与 PDK 锁定

Studio 会自己找工作区的库定义文件：在 Studio 文件夹所在的目录、Studio 文件夹本身或当前目录里找 `cds.lib`、`cds.lib.<x>`
或 `cds_<x>.lib`，找不到才需要手动选。被 INCLUDE 的库定义文件如果不存在或没有读权限（比如同事的），会跳过并给出提示，
只要你选的那个库能访问即可。如果没有已注册的绑定声明这个工艺库，就把这个工艺库当作新 PDK 的器件库：按它的 cell
自动填好器件行，并给出附近找到的模型文件；点 **Resolve terminals and CDF** 后，绑定保存到 `~/.vco-design-studio/bindings`
并锁定。

器件**按电路模块**选择：gm 核心（nmos、pmos）、主电容阵列（开关、电容、偏置电阻）、辅助电容阵列（默认与主阵列相同，
勾选后可单独选）、电感 / 变压器（固定为 analogLib 的理想电感，结构在 **Passive structures…** 里选）；理想电容、理想电阻
同样固定用 analogLib。每行列出器件库的全部 cell；MOS 行旁有 Vt 下拉框，只列出该 cell 在库里实际存在的阈值档位。新 PDK
的默认器件按通用的命名规则猜测：gm 用 RF 版 MOS，阵列开关优先 lvt 档，电容和电阻优先三端版本，端子多于四个的 MOS 不会
被选中。三端电容 / 电阻的衬底端接所在 cell 的地；带额外端子的 MOS 要你确认接法后才会使用。只有全局器件的旧绑定生成结果
与之前完全一致。详见 [docs/BINDINGS.md](docs/BINDINGS.md) 的 “Devices by module”。

没有配置 native runtime profile 时，Studio 使用你的 shell 在 `PATH` 或 `$CDSHOME` 下找到的 `virtuoso`（和 `ocean`）；
只有要用另一套 Virtuoso 或环境脚本时才需要 profile。

在 Virtuoso 工作区里选一个已有的库作为项目的**工作库**（Device binding 页：**Choose cds.lib…**，再从列表中选库；或用
`launch worklib set`）。Studio 读出这个库挂接的工艺库，并锁定在 `technology` 或 `pdk.aliases` 中声明了这个名字的
已注册绑定：匹配依据只来自你自己的绑定，程序不内置任何工艺名。锁定后再换别的 PDK 会先询问。之后原生构建把新 cell
写进这个库（库里已有的同名 cell 只有在你确认或加 `--overwrite` 后才会被替换），`launch native export` 不给
`--library` 时也写进它。没有绑定匹配时，面板出现 **New PDK: onboard…**，以该工作区进入新 PDK 接入流程。

挂接关系先从库文件中直接读取；**Check with Virtuoso** 再用只读批处理核对，Virtuoso 只通过你的 native runtime profile
启动，site 中设置了 `sim_lock_command` 前缀时在它之下运行（这时选库后不会自动核对，因为可能要排队等资源，需要手动点按钮）。交给 Flux 时带上工作区、`cds.lib` 和库名（`TFGEN_WORKSPACE`、
`TFGEN_CDS_LIB`、`TFGEN_LIBRARY`）：Flux Studio v1.3.1 及以上会自动打开这个库；v1.3.0 可以使用，但不会自动载入该库。
`examples/make_work_library.py` 可生成一个虚构的示例工作区（库 `MY_VCO_LIB` 挂接 `example_tech`，它是 `demo_a` 的别名），见下面的 Agent CLI。详见
[docs/WORK_LIBRARY.md](docs/WORK_LIBRARY.md)。

## 参数识别

从工作区解析绑定时，器件 master 的每个 CDF 参数（参数名、提示文字、单位、类型、默认值以及 Spectre 参数名）都与
`data/pdk_param_aliases.json` 比对打分。这张表按器件类型列出通用参数名：MOS 的 `l` / `w` / `nf` / `nfin` / `m`，MOM 的
finger 长度与数量、起止金属层，MIM 尺寸，电阻的 `w` / `l` / `segments` 等。提示文字以中心词为准（"fingers Width"
是宽度）；提示文字或单位与参数名矛盾时降分；低分或只靠提示文字命中的结果不会被静默采用，而是在 **Device parameter
mapping** 表中标出待确认。双击一行可以改名，修改可存进绑定，或存为用户覆盖文件（之后每次载入该 PDK 自动应用）。

FinFET 器件的**每 finger 的 fin 数**（`nfin`）和 **finger 数**（`nf`）分开处理。角色用
`"fin": {"parameter": "nfin", "w_per_fin": ...}` 说明 Studio 的单 finger 宽度如何换算成 fin 数；之后网表和原生原理图
写 fin 数和 finger 数，不写宽度。没有这条规则的绑定保持不变。详见 [docs/NEW_PDK.md](docs/NEW_PDK.md) "Parameter recognition"。

## Agent CLI

下面每条命令在完成快速开始后，从仓库根目录原样运行即可（工程文件和生成目录就是快速开始写在仓库旁边的那些）。需要外部工具的命令单独列出。

```sh
./launch --help
./launch catalog
./launch describe class_b --variant tail
./launch pack list
./launch pack info class_b
./launch pack verify class_b
./launch pdk list
./launch pdk check demo_a --purpose netlist        # 退出码 0：占位模型文件可读
./launch pdk check demo_a --purpose simulate       # 退出码 2：占位文件不定义任何器件模型
./launch passive status                            # 报告是否找到 Flux
./launch passive show --project ../example-project.json
./launch project class_b --variant nmos --binding demo_a \
    --set magnetics.L_TANK.structure=differential_inductor --output ../p2.json
./launch spec-check examples/spec.json
./launch kb check
./launch schematic check class_b nmos
./launch topology check class_b nmos
```

用虚构示例工作区演示工作库（不启动 Virtuoso：`--no-probe` 只读库文件）。项目被锁定到 `demo_a`，原生导出不给
`--library` 时目标是 `MY_VCO_LIB`：

```sh
"$VCO_STUDIO_PYTHON" examples/make_work_library.py ../example-workspace
./launch worklib libs ../example-workspace
./launch worklib set ../example-project.json --cds-lib ../example-workspace --library MY_VCO_LIB --no-probe --output ../example-project-wl.json
./launch worklib show ../example-project-wl.json
./launch generate ../example-project-wl.json --output ../example-generated-wl
./launch native export ../example-generated-wl --cell MYVCO --output ../native-wl
```

原生导出理想视图（默认，不运行仿真器或 Virtuoso）。`--workspace` 必须是含 `cds.lib` 文件的目录（导出脚本只要有空文件即可；真正执行脚本需要你自己的 Virtuoso 工作区）：

```sh
mkdir -p ../ws && touch ../ws/cds.lib
./launch native export ../example-generated --library MYLIB --cell MYVCO --workspace ../ws --output ../native
```

逐磁件 EM 视图（`--magnet-views nport`）要求先为每个磁件导入 EM Touchstone，并在导入之后重新生成设计（导入前生成的目录没有 EM 记录）。`../L_TANK.s3p` 代表你自己为 `L_TANK` cell 做的 EM 结果（文件端口顺序 P、N、CT，参考 `stack_bottom`），见 [PASSIVE.md](docs/PASSIVE.md)：

```sh
./launch passive import-snp ../example-project.json ../L_TANK.s3p --magnet L_TANK --ports P,N,CT --reference stack_bottom --accept --enable
./launch generate ../example-project.json --output ../example-generated-em
./launch native export ../example-generated-em --library MYLIB --cell MYVCO --workspace ../ws --output ../native-nport --magnet-views nport
```

设计任务（先用 `flow-init` 建任务目录，再取下一步）：

```sh
./launch flow-init --spec examples/spec.json --workspace ../task
./launch flow-next ../task
```

结构包导出再安装的往返。自带包的 id 相同，所以校验时关闭自带包，只搜索新目录：

```sh
./launch pack export class_b --out ../class_b.zip
mkdir -p ../packs
VCO_PACKS_BUNDLED=0 VCO_PACKS_PATH=../packs ./launch pack install ../class_b.zip --to ../packs
VCO_PACKS_BUNDLED=0 VCO_PACKS_PATH=../packs ./launch pack verify class_b
```

需要 Flux Studio v1.3.0 及以上（见可选集成）；没有 Flux 时退出码 1，并提示未找到 Flux：

```sh
./launch passive check ../example-project.json
```

开始设计流程前阅读[入口技能](skills/eda-vco-design/SKILL.md)。`./launch quickstart` 介绍流程命令。用户必须提供自己的实测证据；本版本不附实测查找表或性能排名，空证据返回未知。需要求解器的命令与离线快速开始分开说明。

## 可选集成（Integrations）

Flux Studio、磁件拟合工具、Tank Scan Lab、Z11 和 **external circuit optimizer（外部电路优化器）** 均为可选外部工具，需用户自备并配置；仓库不附带，离线浏览和生成也不依赖它们。在 `VCO_SITE` 指定的 site JSON 中，用 `tools.flux`、`tools.fmp`、`tools.caplab`、`tools.z11` 和 `tools.optimizer` 设置兼容源码目录。

- **Flux Studio v1.3.0 及以上**（自带 Studio 调用的接口 `flux_api.py`）为无源结构对话框提供磁件结构库和离线检查，并为逐磁件模型生成 EM 交接包。有工作库时交接还会传递库名（`TFGEN_LIBRARY`），**Flux Studio v1.3.1 及以上**会自动载入；v1.3.0 会忽略它，需要在 Flux 中自己选库。更早的 Flux 版本没有 `flux_api.py`，不会被识别。没有 Flux 时 Studio 降级运行：`launch passive status` 报告未找到 Flux，`launch passive show` 和对话框保留结构包的默认磁件（不能改选其他结构），`launch passive check` 退出码 1、`launch passive handoff` 退出码 2（未找到 Flux），理想模型和导入的 EM（Touchstone）模型照常可用。上面的无源结构截图用的是替身结构库，不是 Flux 发布版。
- Tank Scan Lab 后处理实测双端口 Y 矩阵并导出工作簿；求解器 AC 测量由 Studio 的 `bank-ac` 执行，无源导出本身不是实测数据。
- Z11 分析静态无源 RLC/互感投影，不代表完整有源振荡器或相噪。
- 外部电路优化器需兼容的 `circuit_optimizer` 模块和显式 evaluator，后者提供状态、可行性、违例和证据；搜索结果的电气资格由 evaluator 的测量决定。

用 `./launch site` 查看已配置的工具目录。缺少工具仅影响对应可选功能，不影响离线快速开始。

## 限制

- 原生导出只有封装层级（flat）。Active/Passive 分离层级、逻辑分离（`--no-layout`）以及所有依赖版图链的功能（版图生成、版图包、在版图中切换磁件结构、Passive_TOP n-port、腿长规划）都不在本版本中。`--magnet-views` 用于 flat 导出。
- 磁件结构选择随设计和原生回执一起记录；原理图里的磁件 cell 保持理想模型，除非要求生成逐磁件模型视图。
- 快速模型和拟合视图（`schematic_fit`）需要绑定声明标定（`magnetics.quick_calibrated`、`magnetics.fit_calibrated`）；示例绑定没有声明，因此不生成这些视图。
- 合成尺寸仅用于软件演示，不保证起振、调谐范围、相噪、可靠性或 PVT。拓扑图省略部分细节，电气连接以电路图（Circuit graph）为准。
- 外部工具适配器依赖用户的兼容安装。稀疏代表码不能证明全频段覆盖。程序不做物理版图、DRC/LVS 签核或提取。本次公开版本未验证真实 EDA 执行（包括工作库的 Virtuoso 核对和写入工作库的原生构建）；参数识别只用合成 CDF 数据测试过。

## 未随仓库提供的内容

以下内容不随本仓库提供：

- 真实结构包（论文结构及其画法、查找表数据、证据和磁件配方）。仓库只带合成的 Class-B 示例包，在 `packs/schematic/class_b/`。
- 真实 PDK 的器件绑定。`data/pdk_bindings/demo_a.json` 是虚构的，请换成你自己核实过的绑定（见 [docs/NEW_PDK.md](docs/NEW_PDK.md)）。
- 版图链：版图生成器、版图包、分离层级、版图寄生工具。
- 来自真实设计的知识、证据和查找表数据。
- 可选的外部工具（Flux Studio、磁件拟合工具、Tank Scan Lab、Z11、外部电路优化器），以及你自己的 Cadence 和 Spectre 环境。

需要其中某一项，或想为你的环境要一个示例，请在 [GitHub Issues](https://github.com/chloeyntu-byte/vco-design-studio/issues) 提出，维护者会在那里回复。

## RF-FIELDWORK

- 总站（全部工具、演示片与项目进展）：https://rf-fieldwork.com/?lang=zh
- 本工具介绍页（含配音演示片）：https://rf-fieldwork.com/vco/?lang=zh
- VCO 结构实验室（在浏览器里调各个结构）：https://rf-fieldwork.com/vco-lab/

其他开源工具：

- [Flux Studio](https://github.com/chloeyntu-byte/flux-studio)：参数化射频无源器件、EMX 扫参、多目标优化与 SNPFit 拟合
- [Tank Scan Lab](https://github.com/chloeyntu-byte/tank-scan-lab)：LC 谐振腔扫描（f0、Rp、gm、起振裕量、损耗分摊）、电容阵列 C/Q 与谐振
- [Layout 3D Viewer](https://github.com/chloeyntu-byte/layout-3d-viewer)：三维阅读版图、定位 pin、追踪连接
- [VCO ISF Explorer](https://github.com/chloeyntu-byte/vco-isf-explorer)：ISF、闪烁噪声上变频与相噪贡献
- [Crescendo](https://github.com/chloeyntu-byte/crescendo)：在 Cadence Maestro 里自动优化器件尺寸

## 许可

MIT，见 [LICENSE](LICENSE)。
