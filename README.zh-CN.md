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

- 从已安装的**结构包**浏览 LC VCO 结构，查看分层连接图、概念图和论文画法拓扑图。结构包用 `launch pack ...` 或 **Structure packs** 对话框安装、校验、导出和移除；仓库自带一个合成的 Class-B 示例包。
- 以**器件绑定**注册 PDK：供电电平取自绑定，设计身份与文件路径无关；`launch pdk check` 列出绑定在网表、可制造几何、原生导出、LVS 源网表上还缺什么。新 PDK 可用 `launch pdk onboard` 从 Virtuoso 工作区接入。
- 在 **Passive structures…** 对话框或用 `launch passive ...` 为每个电感、变压器 cell 选择**磁件结构**（需要 Flux Studio v1.3.0 及以上；找不到时保留结构包默认值，见可选集成）。中心抽头由拓扑决定；只有带屏蔽地（PGS）或地环时磁件 cell 才有 GND 脚。
- 为每个磁件选择**前仿模型**：理想、快速模型、导入的 EM Touchstone 或其分段腿拟合，并带进网表和原生原理图视图（`--magnet-views`）。几何与设计不一致只给警告，确认后可以启用。
- 从统一电气图生成 Spectre 电路、测试台和不可变清单；导出原生 OA 构建脚本，把每个设计封装成可复用的层级并画好 symbol，封装后的网表与电气图逐器件核对一致。
- 通过 CLI 驱动有预算的设计流程、证据检查和资格验证阶段；`skills/` 提供九份 Agent 工作流说明。

| 结构包 | 无源结构（截图用的是替身结构库） |
|---|---|
| ![结构包对话框](docs/screenshots/packs.png) | ![无源结构对话框](docs/screenshots/passive.png) |

## 环境要求

需要 **Python 3.11+**、桌面界面所需的 **Tk 8.6** 和 NumPy。应用本身要求 Python 3.11+ 和 Tk 8.6（内置的 RF-FIELDWORK 主题单独可在更旧版本上运行，应用不行）。无需其他 GUI 框架。已测试平台为 Linux。

结构包管理、结构浏览、连接图、用结构包默认值的无源结构选择和示例生成都不需要 Cadence 或 Flux。结构库和 Flux 交接需要 Flux Studio v1.3.0 及以上。原生器件发现、构建及真实仿真需要用户自己的兼容 Cadence/Spectre 安装、器件库、模型和许可环境。Flux Studio、磁件拟合工具、Tank Scan Lab、Z11 和外部电路优化器都是可选外部工具，在 site 配置中单独指定，仓库不附带。

## 安装与快速开始

下载或克隆仓库后执行：

```sh
python3.11 -m pip install -r requirements.txt
export VCO_STUDIO_PYTHON="$(command -v python3.11)"
./launch pack list
./launch pdk list
./launch gui --runtime ../vco-runtime
```

点击 **Load example** 查看连接图，再点击 **Generate circuit files**。程序会在所选运行目录下创建电路文件，不启动仿真。示例中的器件名和尺寸为虚构数据；占位 include 不定义可工作的半导体模型。

也可使用 CLI：

```sh
./launch project class_b --variant nmos --binding demo_a --output ../example-project.json
./launch generate ../example-project.json --output ../example-generated
./launch pack verify class_b
```

自带的结构包 `packs/schematic/class_b/`（变体 `nmos`、`tail`）和绑定 `data/pdk_bindings/demo_a.json` 都是**合成的**：所有数值均为虚构，不来自任何真实设计或 PDK。比较须使用用户自己的测量。

输出目录须为新目录或空目录，运行产物须与程序目录分离。

## 配合 Cadence 使用

为你的 PDK 写一个绑定（以 `data/pdk_bindings/demo_a.json` 为起点，或对 Virtuoso 工作区运行 `launch pdk onboard --workspace /path/to/workspace`），放进 site JSON 的 `binding_dirs` 所列目录或 `$VCO_BINDINGS_PATH`。`launch pdk check <id>` 列出缺少的能力。详见[接入新 PDK](docs/NEW_PDK.md)和[器件绑定配置](docs/BINDINGS.md)。

用 `VCO_STUDIO_NATIVE_PROFILE`（或 site JSON 的 `native_profile`）指定用户 JSON，其中填写 `virtuoso`，按需填写 `ocean`、`environment_script` 和 `runtime_root`；用 `pdk_workspaces` 把每个 PDK 对应到一个工作区。真实仿真使用 `VCO_SPECTRE`，可选 `VCO_CADENCE_ENV`。`VCO_SITE` 指向 site JSON，中性格式见 `examples/site.example.json`。仓库不附机器 profile 或工艺包。

真实结构包放进 `packs_dirs` 或 `$VCO_PACKS_PATH` 所列目录（`launch pack install <zip|目录>`），见[结构包](docs/PACKS.md)。Flux Studio 通过 `$VCO_FLUX_PATH` 或 `tools.flux` 找到，见[无源结构](docs/PASSIVE.md)。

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

- **Flux Studio v1.3.0 及以上**（自带 Studio 调用的接口 `flux_api.py`）为无源结构对话框提供磁件结构库和离线检查，并为逐磁件模型生成 EM 交接包。更早的 Flux 版本没有 `flux_api.py`，不会被识别。没有 Flux 时 Studio 降级运行：`launch passive status` 报告未找到 Flux，`launch passive show` 和对话框保留结构包的默认磁件（不能改选其他结构），`launch passive check` 退出码 1、`launch passive handoff` 退出码 2（未找到 Flux），理想模型和导入的 EM（Touchstone）模型照常可用。上面的无源结构截图用的是替身结构库，不是 Flux 发布版。
- Tank Scan Lab 后处理实测双端口 Y 矩阵并导出工作簿；求解器 AC 测量由 Studio 的 `bank-ac` 执行，无源导出本身不是实测数据。
- Z11 分析静态无源 RLC/互感投影，不代表完整有源振荡器或相噪。
- 外部电路优化器需兼容的 `circuit_optimizer` 模块和显式 evaluator，后者提供状态、可行性、违例和证据；搜索结果的电气资格由 evaluator 的测量决定。

用 `./launch site` 查看已配置的工具目录。缺少工具仅影响对应可选功能，不影响离线快速开始。

## 限制

- 原生导出只有封装层级（flat）。Active/Passive 分离层级、逻辑分离（`--no-layout`）以及所有依赖版图链的功能（版图生成、版图包、在版图中切换磁件结构、Passive_TOP n-port、腿长规划）都不在本版本中。`--magnet-views` 用于 flat 导出。
- 磁件结构选择随设计和原生回执一起记录；原理图里的磁件 cell 保持理想模型，除非要求生成逐磁件模型视图。
- 快速模型和拟合视图（`schematic_fit`）需要绑定声明标定（`magnetics.quick_calibrated`、`magnetics.fit_calibrated`）；示例绑定没有声明，因此不生成这些视图。
- 合成尺寸仅用于软件演示，不保证起振、调谐范围、相噪、可靠性或 PVT。概念图省略部分细节，电气连接以 circuit graph 为准。
- 外部工具适配器依赖用户的兼容安装。稀疏代表码不能证明全频段覆盖。程序不做物理版图、DRC/LVS 签核或提取。本次公开版本未验证真实 EDA 执行。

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
