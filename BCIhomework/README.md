# 专注力大富翁 · BCI 课程期末作业

> 玩法与普通大富翁相同，唯一区别：**骰子由脑机接口检定的专注度决定**。
> 专注度越过阈值开始检定，跌破阈值结束，由期间的专注水平与保持时长决定骰点。

## 仓库结构

| 路径 | 内容 |
|---|---|
| [`专注力大富翁_设计说明书.md`](专注力大富翁_设计说明书.md) | 完整设计文档：需求、架构、信号链、计分模型、游戏规则、测试方案 |
| [`focus-monopoly/`](focus-monopoly/) | 可运行 demo（Python 标准库 + numpy，浏览器单文件界面） |
| [`focus-monopoly/docs/真机连接调试指南.md`](focus-monopoly/docs/真机连接调试指南.md) | JL-EEG-NF-I 接入手册：环境自检 → BDF 回放 → HID 直读 → 故障排查 |
| `output/` | 设计说明书导出产物（.docx / .html） |

## 快速开始

```bash
cd focus-monopoly
python run.py                     # 默认模拟源：按住空格蓄力
python -m backend.tests.selftest  # 103 项自检
```

没有设备也能验证完整信号链（合成一段标准 BDF 并回放）：

```bash
python -m backend.tools.make_test_bdf
python run.py --config data/test_rest_focus.bdf.config.json
```

## 实验机上从零跑通（一键）

仓库自带项目级技能 `.workbuddy/skills/bci-lab-onboard/`：把「刚拉下来」到「接上真机、标定完成」拆成 5 道有客观证据的关。在 WorkBuddy 里打开本仓库后说一句「配置环境」或「连接脑机接口」即可触发；也可以直接跑脚本：

```bash
python .workbuddy/skills/bci-lab-onboard/scripts/lab.py check --fix   # 关1 体检：Python/依赖/自检/端口/配置
python .workbuddy/skills/bci-lab-onboard/scripts/lab.py smoke         # 关2 冒烟：真启动一次，核对数据源
python .workbuddy/skills/bci-lab-onboard/scripts/lab.py anchor --bdf "D:/录制/x.bdf" --rest 60  # 关5 标定锚点
```

| 关 | 目标 | 通过证据 |
|---|---|---|
| 1 体检 | 这台机器能跑项目 | `结论 可以往下走（阻塞 0 项）` |
| 2 无设备 | 模拟源能玩 | `数据源 simulator:space-hold` + `PASS` |
| 3 BDF 链路 | 文件→滤波→EI→分数全对 | `数据源 replay:bdf`、EI 约 -3、SQI ≈ 99 |
| 4 接真机 | 录到一段自己的 BDF | 探针读出 8 个可读通道名 |
| 5 标定验收 | 分数跟着人走 | 过阈比例合理、`replay:bdf`、自检仍全过 |

接设备的细节（接线表、指示灯、阻抗、软件流程）在技能内 `references/device-jl-eeg-nf-i.md`，长版原理与失败分支见 [`focus-monopoly/docs/真机连接调试指南.md`](focus-monopoly/docs/真机连接调试指南.md)。

## 三级采集路径

| 路径 | 状态 | 说明 |
|---|---|---|
| `simulator` | ✅ 默认 | 空格蓄力模拟源，用于没有设备时的开发与演示 |
| `bdf` | ✅ 可用 | 官方软件终端录制的 BDF 回放，走完整滤波→频带→EI→归一化链路 |
| `hid` | ✅ 已打通 | USB HID 直读：8 导 2000 Hz、24 位、帧格式 `55 seq 01 18 <24B> sum`，实测零丢帧 |

HID 帧格式、采样率与幅值换算均在 `backend/acquisition/hid_device.py` 顶部记录，
依据是 2026-12-04 对该设备的实测抓包（20000 帧校验全过、2000.0 Hz）。
设备侧工具：

```bash
python -m backend.tools.calibrate_live watch          # 涂膏时看接触质量
python -m backend.tools.calibrate_live run --rest 60 --focus 90   # 现场标定，写 local.json
```

上层（信号处理 / 状态机 / 计分 / 游戏）不感知数据来源，换设备时只替换 `backend/acquisition/` 下的适配器。

## 未随仓库分发

- `脑电生物反馈仪说明书(2)(2).pdf` —— 厂商手册，版权归江西杰联医疗设备有限公司
- `脑电预处理基本步骤.mp4` —— 69 MB，超出常规仓库体积预期

两者都是课程参考资料；`focus-monopoly/data/` 下的 BDF 是生成物，可用 `make_test_bdf` 随时重建。
