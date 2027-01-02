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

- 从已安装的**结构包**浏览 LC VCO 结构：论文画法的拓扑图；按封装层级逐个 cell 画出的**电路图**（每个网络都是一条实际连线，信息面板给出对应的 PDK 器件和网表实际写出的每个参数）；以及器件 / 连接表。结构包用 `launch pack ...` 或 **Structure packs** 对话框安装、校验、导出和移除；仓库自带 Class-B（NMOS、尾电流和 CMOS 三个变体），其他结构都是[单独下载的结构包](#结构包在哪里下载怎么安装)。
- 以**器件绑定**注册 PDK：供电电平取自绑定，设计身份与文件路径无关；`launch pdk check` 列出绑定在网表、可制造几何、原生导出、LVS 源网表上还缺什么。新 PDK 可用 `launch pdk onboard` 从 Virtuoso 工作区接入，器件参数按 CDF（参数名、提示文字、单位）**自动识别**；FinFET 器件的 fin 数和 finger 数分开处理。
- 把项目绑定到 Virtuoso 工作区中的一个**工作库**：按它挂接的工艺库锁定对应的已注册 PDK，原生构建把新 cell 直接写进这个库，交给 Flux 时一并带上（`launch worklib ...`）。
- 在 **Passive structures…** 对话框或用 `launch passive ...` 为每个电感、变压器 cell 选择**磁件结构**（需要 Flux Studio v1.3.0 及以上；找不到时保留结构包默认值，见可选集成）。中心抽头由拓扑决定；只有带屏蔽地（PGS）或地环时磁件 cell 才有 GND 脚。
- 为每个磁件选择**前仿模型**：理想、快速模型、导入的 EM Touchstone 或其分段腿拟合，并带进网表和原生原理图视图（`--magnet-views`）。几何与设计不一致只给警告，确认后可以启用。
- 从统一电气图生成 Spectre 电路、测试台和不可变清单；导出原生 OA 构建脚本，把每个设计封装成可复用的层级并画好 symbol，封装后的网表与电气图逐器件核对一致。
- 导出 **Active / Passive 拆分**（`--hierarchy split`、`--no-layout`）：TOP 左边 Active_TOP、右边 Passive_TOP，Passive_TOP 上有逐磁件视图，并通过文件接口对接外部版图工具、优化器和 Flux（[接口约定](docs/INTERFACE_V1.md)）。
- 在 Advanced tools 打开 **VCO TB Generator**：在其中点一次即可在工作库的同一个 TB cell 里生成 schematic、config 和 maestro；电源、偏置、温度和默认码在那里设置。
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

点击 **Load example** 查看拓扑图和电路图，再点击 **Generate**。程序会在所选运行目录下创建电路文件，不启动仿真。示例绑定里的器件名、尺寸限制和电源电压是虚构的，电路尺寸是 Class-B 结构包的默认值（见下文）；占位 include 不定义可工作的半导体模型。

也可使用 CLI：

```sh
./launch project class_b --variant nmos --binding demo_a --output ../example-project.json
./launch generate --project ../example-project.json --out ../example-generated
./launch pack verify class_b
```

自带的结构包 `packs/schematic/class_b/`（变体 `nmos`、`tail`、`cmos`）的默认尺寸和线圈取自我们自己的一个示例设计，不含 PDK 文件和模型，也不是实测结果；绑定 `data/pdk_bindings/demo_a.json` 是虚构的。比较须使用用户自己的测量。

输出目录须为新目录或空目录，运行产物须与程序目录分离。

## 结构包：在哪里下载，怎么安装

仓库只自带 Class-B。其余五种结构各是一个单独的 zip，里面有电路结构包和自动设计用的配方，需要 VCO Design Studio **v1.4.0**
及以上。[工具介绍页](https://rf-fieldwork.com/vco/#packs)上也有全部下载链接。

| 结构 | 变体 | 下载 |
|---|---|---|
| **Hegazi 尾电感二次谐波滤波结构** | `tail`, `top`, `voltage` | [ds-pack-hegazi-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-hegazi-1.1.1.zip) |
| **Murphy 隐式共模谐振结构** | `nmos`, `cmos` | [ds-pack-murphy-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-murphy-1.1.1.zip) |
| **Lim 逆 F 类变压器耦合结构** | `inverse_f` | [ds-pack-lim-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-lim-1.1.1.zip) |
| **Guo 宽带谐波整形结构** | `wideband` | [ds-pack-guo-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-guo-1.1.1.zip) |
| **Du 双核二次谐波自动跟踪结构** | `autotracking` | [ds-pack-du-1.1.1.zip](https://pll-vco-hub.pages.dev/downloads/packs/ds/ds-pack-du-1.1.1.zip) |

**下载规则。** 文件放在 PLL / VCO 知识站。在[讨论区](https://pll-vco-hub.pages.dev/forum/)每发一次言（发帖、回复都算）得 1 次下载次数，每个结构包扣
**2 次**，各包分别计算；同一个文件 30 分钟内重复下载不再扣。次数记在浏览器里，发言和下载要用同一个浏览器。次数不够时，
链接会打开说明页。

**在界面里安装。** 点页眉的 **Structure packs**，再点 **Install zip…**，选下载的 zip（不用解压）。结构按钮立即出现，不用重启。
选中结构包后点 **Verify** 可以核对。

**用命令行安装**（以 Hegazi 为例）：

```sh
./launch pack install ds-pack-hegazi-1.1.1.zip
./launch pack verify hegazi                 # "status": "ok"，含自检
./launch pack verify hegazi.autodesign
./launch project hegazi --variant tail --binding demo_a --output ../hegazi.json
./launch generate --project ../hegazi.json --out ../hegazi-generated
```

包里只有数据，没有 Python 代码，不需要 `--trust-code`。默认装进程序目录的 `packs/`。如果希望换新版本程序目录后不用重装，就装到
自己的目录：安装前和每次启动程序前都设好 `VCO_PACKS_PATH`（或在 site JSON 里写 `packs_dirs`）：

```sh
mkdir -p ~/vco-packs
export VCO_PACKS_PATH=~/vco-packs
```

安装新版本的包之前要先移除旧的，先移除配方，再移除结构：`./launch pack remove hegazi.autodesign`，然后
`./launch pack remove hegazi`。

用 `sha256sum` 核对下载的文件：

```
635af42802481865404351de94083503ef90eb04f2683aa8a7171f22820722f2  ds-pack-hegazi-1.1.1.zip
2947c7ae3658bfe30be5c2fb6ac40d8f745daa43918e48e8488f184c1f7b209e  ds-pack-murphy-1.1.1.zip
99885675ebcc1e85c1ec8aa436118e936d6f40f589fa107a93c6453c145f57b3  ds-pack-lim-1.1.1.zip
fe48e236b86c4c75a8b85806b2320b11dd6fe91e1e495eeeeeec7246aa8d8aca  ds-pack-guo-1.1.1.zip
55fad4001df50a622ab36fbb2bce0a7121867187798eaca0c8e5744b22107c7c  ds-pack-du-1.1.1.zip
```

结构包采用 MIT 许可。电路按公开论文实现，包里不含论文的图和原文。论文引用见[介绍页](https://rf-fieldwork.com/vco/#packs)，
包格式见 [docs/PACKS.md](docs/PACKS.md)（英文）。

## 与 Flux Studio、VCO TB Generator 配合

三个工具各自安装，之间用文件交接。本版本与 Flux Studio v1.5.1、VCO TB Generator v1.10.0 配套。

| 步骤 | 工具 | 做什么 |
|---|---|---|
| 1 | VCO Design Studio | 选结构、绑定 PDK，点 **Generate**，得到网表和原生原理图，磁件先用理想模型。 |
| 2 | [Flux Studio](https://github.com/chloeyntu-byte/flux-studio) | **Passive structures…** > **Hand off to Flux for EM…** 把每个电感、变压器交过去，在 Flux 里定尺寸、做 EM。 |
| 3 | VCO Design Studio | 单个磁件用 **Import EM result…**，整个 Passive_TOP 用 **Use EM result…**，然后再点一次 **Generate**。 |
| 4 | [VCO TB Generator](https://github.com/chloeyntu-byte/vco-testbench-generator) | **Advanced tools** > **Open VCO TB Generator** 把设计、EM 视图和控制码交过去，由它写出测试台的 schematic、config 和 maestro。 |

Flux 也有自己的结构包：公开版 Flux 只自带差分电感，含变压器或八角电感的结构在第 2 步需要装对应的
[Flux 结构包](https://rf-fieldwork.com/flux/#packs)。流程说明见[工具配合](https://rf-fieldwork.com/vco/#flow)，逐个文件的交接见
[docs/MANUAL_FLOW.md](docs/MANUAL_FLOW.md)（英文）。

## 界面导览

窗口由页眉（全局操作 **Structure packs**、**Passive structures…**、**Open project**、**Save project**）、结构家族按钮行、
左侧设置面板和右侧四个页面组成，详见 [docs/UI.md](docs/UI.md)。界面文字缺省为英文，在站点配置里写
`"ui": {"language": "zh"}` 就是中文。下面按英文界面写按钮名。

- **左侧 Design 页**：拓扑变体、设计频率、调谐码、调谐阵列单元（每个器件变化的参数、真实参数名和当前值）、理想无源配置（L、Q）和输出目标。**Generate** 生成电路文件，并在已选工作库且 Virtuoso 可用时构建原生 cell。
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

结构包逐个[下载安装](#结构包在哪里下载怎么安装)；包格式和全部命令见 [docs/PACKS.md](docs/PACKS.md)（英文）。Flux Studio 通过 `$VCO_FLUX_PATH` 或 `tools.flux` 找到，见[无源结构](docs/PASSIVE.md)。

## 工作库与 PDK 锁定

Studio 会自己找工作区的库定义文件：在 Studio 文件夹所在的目录、Studio 文件夹本身或当前目录里找 `cds.lib`、`cds.lib.<x>`
或 `cds_<x>.lib`，找不到才需要手动选。被 INCLUDE 的库定义文件如果不存在或没有读权限（比如同事的），会跳过并给出提示，
只要你选的那个库能访问即可。加载库定义后会在后台登记新发现的工艺库。选择工作库后，Studio 自动识别并锁定 PDK，
Virtuoso 可用时首次使用该 PDK 会读取端子和 CDF。找不到模型时会打开文件选择窗口。
从 v1.5.0 起，没有选定工作库时窗口不会自动启动 Virtuoso 读器件值，需要时按 **Read device values from the PDK**。

器件**按电路模块**选择：gm 核心（nmos、pmos）、主电容阵列（开关、电容、偏置电阻）、辅助电容阵列（默认与主阵列相同，
勾选后可单独选）、电感 / 变压器（固定为 analogLib 的理想电感，结构在 **Passive structures…** 里选）；理想电容、理想电阻
同样固定用 analogLib。每行列出器件库的全部 cell；MOS 行旁有 Vt 下拉框，只列出该 cell 在库里实际存在的阈值档位。新 PDK
的默认器件按通用的命名规则猜测：gm 用 RF 版 MOS，阵列开关优先 lvt 档，电容和电阻优先三端版本，端子多于四个的 MOS 不会
被选中。三端电容 / 电阻的衬底端接所在 cell 的地；带额外端子的 MOS 要你确认接法后才会使用。只有全局器件的旧绑定生成结果
与之前完全一致。详见 [docs/BINDINGS.md](docs/BINDINGS.md) 的 “Devices by module”。

没有配置 native runtime profile 时，Studio 使用你的 shell 在 `PATH` 或 `$CDSHOME` 下找到的 `virtuoso`（和 `ocean`）；
只有要用另一套 Virtuoso 或环境脚本时才需要 profile。

在 Device binding 页选择 **Choose cds.lib…** 并从列表选工作库。命令行可用
`launch worklib bind --cds-lib F --library L` 识别并登记 PDK，用 `launch worklib set` 将工作库写入项目。
工艺库名、器件库名和别名的匹配忽略大小写。锁定后换用其他 PDK 会先询问。

Studio 立即读取库文件里的工艺挂接，并在后台用 Virtuoso 只读核对。已配置 `sim_lock_command` 时自动排队。
**Generate** 生成电路文件，并在工作库和原生运行环境可用时写入 cell。替换已有 cell 前会先询问。
交给 Flux 时带上工作区、`cds.lib` 和库名（`TFGEN_WORKSPACE`、`TFGEN_CDS_LIB`、`TFGEN_LIBRARY`）。
Flux Studio v1.3.1 及以上会自动打开这个库。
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
./launch generate --project ../example-project-wl.json --out ../example-generated-wl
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
./launch generate --project ../example-project.json --out ../example-generated-em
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

自动设计系统有自己的入口 `./autodesign`（`./autodesign describe --json`，独立的版本号与[变更记录](vco_studio/autodesign/CHANGELOG.md)，[收发文件](docs/AUTODESIGN_FILES.md)，`./autodesign ui` 打开它的[界面](docs/AUTODESIGN_UI.md)）；原来的 `./launch <同名命令>` 照常可用。

## 可选集成（Integrations）

Flux Studio、磁件拟合工具、Tank Scan Lab、Cap Array Lab 和 **external circuit optimizer（外部电路优化器）** 均为可选外部工具，需用户自备并配置；仓库不附带，离线浏览和生成也不依赖它们。在 `VCO_SITE` 指定的 site JSON 中，用 `tools.flux`、`tools.fmp`、`tools.caplab` 和 `tools.optimizer` 设置兼容源码目录。

- **Flux Studio v1.3.0 及以上**（自带 Studio 调用的接口 `flux_api.py`）为无源结构对话框提供磁件结构库和离线检查，并为逐磁件模型生成 EM 交接包。有工作库时交接还会传递库名（`TFGEN_LIBRARY`），**Flux Studio v1.3.1 及以上**会自动载入；v1.3.0 会忽略它，需要在 Flux 中自己选库。更早的 Flux 版本没有 `flux_api.py`，不会被识别。没有 Flux 时 Studio 降级运行：`launch passive status` 报告未找到 Flux，`launch passive show` 和对话框保留结构包的默认磁件（不能改选其他结构），`launch passive check` 退出码 1、`launch passive handoff` 退出码 2（未找到 Flux），理想模型和导入的 EM（Touchstone）模型照常可用。上面的无源结构截图用的是替身结构库，不是 Flux 发布版。
- Tank Scan Lab 后处理实测双端口 Y 矩阵并导出工作簿；求解器 AC 测量由 Studio 的 `bank-ac` 执行，无源导出本身不是实测数据。
- 端口阻抗（`launch z11`）由 Studio 自己计算，是无源 RLC/互感网络的静态估算，不代表完整有源振荡器或相噪；同时把网络写成 Z11 Studio 文件。只有 2f 网络设计（`launch cmr-design`）需要 `tools.z11`。
- Cap Array Lab、优化器和 ISF Explorer 都在各自的进程里运行：一次工具动作就是一个文件 `<输出目录>/action.json`，手动执行 `launch tool-run <输出目录>/action.json` 结果相同，写出 `result.json`。
- 外部电路优化器需兼容的 `circuit_optimizer` 模块和显式 evaluator，后者提供状态、可行性、违例和证据；搜索结果的电气资格由 evaluator 的测量决定。

用 `./launch site` 查看已配置的工具目录。缺少工具仅影响对应可选功能，不影响离线快速开始。

## 分离层级、版图与交接

原生导出支持 Active_TOP、Passive_TOP 和连接两者的顶层。
可使用逻辑分离生成 SKILL，也可通过外部 `vco.interface.v1` 文件读取版图连接点与 Passive 模型。
版图侧是独立工具，通过文件与 Studio 交接；与本版本配套的是 [VCO Layout Generator](https://github.com/chloeyntu-byte/vco-layout-gen) v2.1.0、[rc-annot](https://github.com/chloeyntu-byte/rc-annot) v2.6.0 和 [Layout RCopt](https://github.com/chloeyntu-byte/layout-rcopt) v1.2.0。要从交接页直接打开 Layout RCopt，在站点配置的 `tools.lrcopt.root` 写它的目录（见 [examples/site.example.json](examples/site.example.json)）。
从 v1.5.0 起，`launch to-layout` 只写文件，要同时打开 Layout RCopt 请加 `--launch`；交接缺省要求跑 DRC，有磁件时还抽取线圈腿下的电容，用 `--no-drc`、`--no-leg-caps` 或交接页的两个勾选项关闭。
详见[原生导出](docs/NATIVE.md)、[交接契约](docs/INTERFACE_V1.md)和[手动串联各工具](docs/MANUAL_FLOW.md)。
示例工艺仅供离线验证。真实工艺规则、模型和工具配置由用户提供。

## 内置共用库（Vendored libraries）

`_vendor/vco_shared` 是 **vco-shared 0.3.14** 的原样拷贝：`vco.interface.v1` 的哈希规则与分离命名（`vcoif`）、
cds.lib 解析（`edautil.cdslib`）、Touchstone 无源性判据（`touchstone`）、包规则（`packkit`）和界面主题（`uikit`），与版图工具、Flux 等共用。DS 经
`vco_studio/kernel/vendored.py` 导入（只把 `_vendor` 加入一次 `sys.path`，拒绝其他来源的副本）。金标向量不随仓库发布；
设置 `VCO_SHARED_GOLDEN` 指向 vco-shared 的 `golden/` 后 `tests/test_vendored.py` 会逐条核对，否则跳过。
更新方法见英文 README「Vendored libraries」；不要直接修改拷贝。
