# The window of the automatic design

`./autodesign ui [--task DIR] [--page task|run|results|deliver|files]` opens it; `--run-dir` is another name of
`--task`. It needs an X display (without one: exit code 2 and a message) and works without Design Studio. Its texts are
Chinese, or English when the site profile has `"ui": {"language": "en"}` ([OVERLAY.md](OVERLAY.md)). The code is `vco_studio/autodesign/ui/`; no design module imports it.

The window starts commands and reads the files they write. It runs no design code, and it does not read a log to know
the state: that is `status.json` ([tool contract](TOOL_INTEGRATIONS.md#tool-contract)). A console can use the same
commands and files.

| Page | Button | Command |
|---|---|---|
| 任务 (task) | 新建任务 | `./launch flow-init --spec T/spec.json --workspace T`, then `./autodesign step init --task T --family F --variant V`. Without the delivery chain: nothing yet, the first run is `autosize` |
| | 打开选中的任务 / 选择目录 | none; reads the directory. A running task shows its progress |
| 运行 (run) | 开始运行 / 继续运行 | `./autodesign run --task T [--until STEP] [--skip A,B] [--use SLOT=STRATEGY]`; the output of `autosize`: `./autodesign run --design O/design …` |
| | 取消运行 | the file `T/control/cancel`; SIGTERM to the process when it still runs 20 s later |
| 结果 (results) | 打开证据目录 / 步骤记录 / 设计目录 | the file manager; without one the path goes to the clipboard |
| 交付 (deliver) | 冻结码表 | `./autodesign run --task T --until freeze` |
| | 做 PVT 验证 | `./autodesign run --task T --until verify` |
| | 生成交付包 | `./autodesign run --task T --until deliver` |
| | 在验收界面里打开 | `./launch deliver T --ui` (site tool `delivery_ui`) |
| 文件与串联 (files) | 复制设计目录路径 / 复制选中的路径 | the clipboard |
| | 用 Design Studio 打开该设计 | `./launch gui --project FILE` |

- **What is offered** comes from the commands: the structures from `pack list` (installed `<family>.autodesign` packs
  whose variant the schematic pack has), the PDKs and the installed parts from `describe --json`
  (`capabilities.delivery_chain`, `capabilities.design_studio`), the steps, the skippable ones and the strategy slots from
  `step list`. A new slot or strategy appears without a change here.
- **Not installed, not shown**: the page 交付 without the delivery chain, the Design Studio button without Design
  Studio. A new task is then the output of `autosize` below the task directory (`T/cell`), with the design steps only;
  `autosize` has no option for the center tolerance, so the field is fixed at its 15 %, and no stop for the first run.
- **Settings** (steps to skip, strategies) are passed only when they differ from what the design state has. A stop that
  the flow has already passed is refused, because the run would not meet it and go to the end.
- **Runs** are processes of their own session. Closing the window asks and leaves the run going; opening the task again
  shows it. `T/logs/<time>-run.log` has the command line and stderr, `<time>-run.json` the result document.
- **Site key `ui_environment`**: `{"NAME": "value"}` for the commands of the window, used for variables that are not set.
  A window opened from a desktop lacks what a shell sets, for example the holder name a site's lock command asks for.
