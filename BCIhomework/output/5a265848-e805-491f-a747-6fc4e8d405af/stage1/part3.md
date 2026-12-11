# 第三篇 技术路线

## 16 总体架构

### 16.1 分层架构

系统采用六层架构，自上而下单向依赖，每层只暴露窄接口给上层。这样做的直接好处是：任何一层都可以被替换或模拟，尤其是采集层——没有设备时用模拟源替换，游戏逻辑完全不需要改动。

| 层 | 名称 | 职责 | 关键输出 |
|----|------|------|----------|
| L1 | 采集适配层 | 连接设备、读取原始数据、统一为内部帧格式 | 原始帧（含时间戳、通道、采样率、质量位）|
| L2 | 信号处理层 | 滤波、伪迹检测、分窗、频谱、SQI | 频带功率、质量指数 |
| L3 | 指标评估层 | 计算专注力指数并归一化到 0–100 | 专注力序列 a(t) |
| L4 | 交互状态机 | 迟滞判定、检定生命周期管理、计分 | 检定事件与骰点 |
| L5 | 游戏逻辑层 | 棋盘、经济、卡牌、AI、回合 | 游戏状态 |
| L6 | 表现层 | 渲染、动效、音频、交互 | 用户可见界面 |

数据层（录制、会话、导出）横向贯穿各层，作为旁路写入，不阻塞主链路。

### 16.2 数据流与延迟预算

以开源设备（250 Hz 原始采样）为例，一个采样点从进入系统到影响画面的时间构成如下。

| 环节 | 耗时 | 说明 |
|------|------|------|
| 设备缓冲与传输 | 20–60 ms | USB／串口／BLE，取决于设备 |
| 预处理（滤波、伪迹）| 10–20 ms | 逐样本 IIR，增量计算 |
| 特征窗口（1 s 窗，步长 250 ms）| 约 400 ms | 窗口中心相对当前时刻的延迟，属算法固有延迟 |
| 指标平滑（EMA）| 约 250 ms | 时间常数，可调 |
| 状态机与逻辑 | < 5 ms | 内存计算 |
| WebSocket 传输与渲染 | 16–50 ms | 本地环回 + 一帧渲染 |
| **合计（系统链路）** | **约 100–150 ms** | 不含算法窗口延迟 |
| **合计（感知延迟）** | **约 550–650 ms** | 含窗口与平滑 |

这个量级对回合制游戏是可接受的：玩家蓄力持续 3–12 秒，半秒的滞后不会破坏因果感。但对表现层有一个要求——念力条必须做插值渲染，否则玩家会感到明显的"卡顿式反馈"。这是 NFR-02 与即时反馈层设计的由来。

对于 1 Hz 输出的消费级头环，算法延迟上升到接近 1 秒，此时应缩短 EMA 时间常数（α 提到 0.5）并降低 T_min，避免"动了半天没反应"。

### 16.3 进程与部署形态

采用"本地服务 + 浏览器界面"的两进程形态，而不是单进程桌面应用。

- **后端进程（Python）**：负责设备接入、信号处理、状态机、游戏逻辑权威状态、数据持久化。
- **前端进程（浏览器）**：只做渲染与输入，不保存权威状态。

这样做的核心考虑是**状态权威性**。脑机判定的结果直接决定骰点，如果判定在前端做，玩家（或任何好奇的同学）可以打开控制台改一个变量。把判定放在后端，前端只接收结果，是最省事的正确做法。同时，Python 后端天然对接设备 SDK 与信号处理生态，而浏览器提供了最好的动效开发效率——两边各用擅长的工具。

---

## 17 硬件选型

### 17.1 两条技术路线

| 维度 | 路线 A：消费级注意力头环 | 路线 B：开源多通道脑电 |
|------|--------------------------|------------------------|
| 典型设备 | NeuroSky TGAM 方案头环、BrainLink、同类国产注意力头环 | OpenBCI Cyton（8 通道）、Unicorn Hybrid Black、g.Nautilus |
| 输出 | 设备内置算法给出 0–100 注意力指数，1 Hz | 原始脑电，250–500 Hz，多通道 |
| 通道位置 | 单点，通常前额（Fp1/Fp2 附近）+ 耳垂参考 | 可覆盖 Fz、Cz、Pz、F3、F4 等 |
| 成本 | 数百元 | 数千至数万元 |
| 信号处理工作量 | 极小（设备已封装）| 大（需自建完整管线）|
| 可解释性 | 弱（算法黑盒）| 强（每步可追溯）|
| 抗伪迹能力 | 弱（单通道难分辨眼电与脑电）| 强（多通道可做空间滤波与伪迹分离）|
| 学术表达力 | 一般（"调用设备 SDK"）| 强（"完整实现 BCI 信号链"）|
| 适合场景 | 时间紧、设备有限、重在游戏设计 | 追求技术完整度、有实验室设备 |

### 17.2 推荐方案

**主推路线 B + 路线 A 兜底的双轨设计**，理由如下。

课程作业的评价重点通常在于"是否真正实现了脑机接口链路"，而不仅是"调用了某个设备的 API"。路线 B 让团队能够完整呈现"原始信号 → 预处理 → 特征 → 指标 → 交互"的全过程，在报告与答辩中可论证的空间大得多。同时，多通道带来的伪迹抑制能力，直接决定了游戏在高噪声环境下能不能跑。

但路线 B 的风险是设备不可得或调试耗时超预期。因此系统在 L1 层做统一抽象：上层只认"0–100 的专注力序列 + 质量位"，不关心数据来自 TGAM 还是自建管线。这意味着两条路线可以随时切换，甚至在演示现场从 A 切到 B。

此外必须内置**模拟信号源**作为第三条退路。它不是玩具，而是工程必需：没有它，任何一次设备故障都会让开发停摆；有了它，单元测试、算法回归、演示预案才成立。

### 17.3 采集参数建议

| 参数 | 路线 A | 路线 B |
|------|--------|--------|
| 采样率 | 1 Hz（设备输出）| 250 Hz |
| 通道 | 1（前额）+ 参考 | 8（Fz、Cz、Pz、F3、F4、Fp1、Fp2、参考）|
| 参考方式 | 设备内置 | 乳突平均参考（离线重参考）|
| 阻抗要求 | 设备自检 | < 10 kΩ（干电极 < 20 kΩ）|
| 数据接口 | BLE 串口 | USB 串口／LSL |
| 同步方式 | 设备时间戳 | LSL 时钟同步 |

---

## 18 信号处理管线

本节以路线 B（原始脑电）为准展开。路线 A 直接跳过 L2，把设备输出当作 L3 的结果，仅补一个质量映射。

### 18.1 预处理

| 步骤 | 方法与参数 | 目的 |
|------|-----------|------|
| 1. 重参考 | 乳突平均参考（或 Cz 参考）| 抑制共模噪声，突出皮层活动 |
| 2. 带通滤波 | 0.5–45 Hz，4 阶 Butterworth，二阶节（SOS）形式，零相位 filtfilt | 去除漂移与高频肌电；零相位避免群延迟畸变 |
| 3. 陷波 | 50 Hz 及 100 Hz，IIR notch，Q = 30 | 抑制工频干扰 |
| 4. 通道选择 | 主用 Fz，辅以 F3、F4、Cz | 前额中线与背外侧前额对注意力最敏感 |
| 5. 分窗 | 窗长 1.0 s（250 点），步长 0.25 s，Hann 窗 | 得到 4 Hz 的特征更新率 |

选择零相位滤波（filtfilt）而非因果滤波，是因为本项目是离线批次处理短窗（每 250 ms 处理一次已到的数据），可以接受少量额外延迟换取无相位失真。若后续改为严格实时流式，需换成因果 IIR 并重新评估延迟预算。

### 18.2 伪迹检测

伪迹是本项目最大的工程风险。干电极、无屏蔽环境、被试说话或咬牙，都会让高频功率暴涨——而高频功率正是"专注"指标的分子。如果不处理，游戏会奖励"咬牙"。

| 伪迹类型 | 检测方法 | 判定阈值 | 处理 |
|----------|----------|----------|------|
| 幅值突变 | 任一点绝对值超过 100 µV | 该窗无效 |
| 斜率突变 | 一阶差分 > 20 µV/ms | 整窗标记无效 |
| 眨眼 | Fp1/Fp2 与 F3/F4 的相关系数 > 0.6 且 Fp 峰峰值 > 75 µV | 该窗无效 |
| 肌电（咬牙）| 30–45 Hz 功率占总功率比 > 0.35 | 该窗无效 |
| 工频污染 | 50 Hz 功率占比 > 0.3 | 该窗无效并触发告警 |
| 平线／脱落 | 通道方差 < 1 µV² 持续 1 s | 该通道无效 |

无效窗在进入 L3 时被剔除，同时计入"有效率"。当一次检定中有效窗占比低于 60% 时，按 2.4.4 判定检定作废。这条规则把"设备不好"与"玩家不专注"彻底分开，是 BCI-03 需求的实现。

### 18.3 特征提取

对每个有效窗计算功率谱密度（Welch 法，50% 重叠，频率分辨率约 1 Hz），提取频带功率：

| 频带 | 范围 | 与注意力的关系 |
|------|------|----------------|
| δ | 1–4 Hz | 主要反映眼动与漂移，用于质控 |
| θ | 4–8 Hz | 额区 θ 升高常与走神、疲劳相关 |
| α | 8–13 Hz | 放松闭眼时强，任务投入时去同步（功率下降）|
| β | 13–30 Hz | 主动认知加工时增强 |
| γ | 30–45 Hz | 易受肌电污染，仅作质控参考 |

核心指标采用**参与度指数（Engagement Index）**的变体，即经典的 Pope 指标：

```
EI = ln(P_β,Fz) − ln(P_α,Fz + P_θ,Fz)
```

取对数的目的是让指标分布更接近正态，便于后续线性归一化，同时抑制个体间绝对功率量级差异（有人整体功率高一个数量级，但比值稳定）。

之所以选这个指标而不选更时髦的深度学习方案，有三条实际理由：一是样本量根本不够训练；二是比值指标每一步都能在答辩时解释清楚；三是文献中该指标已被反复验证与"任务投入度"相关，站在已有工作上比自创指标更稳。

同时计算一个辅助指标做交叉验证：

```
TBR = P_θ,Fz / P_β,Fz
```

θ/β 比值与注意力呈负相关，两个指标同向变化时判定更可信；若两者背离，则降低该窗的置信度（权重视为 0.5）。这是一个廉价的置信度机制。

### 18.4 专注力指数归一化

原始 EI 是无量纲的对数比值，跨度因人和因日而异。需要把它映射到稳定的 0–100 区间。

采用**校准锚定的分段线性映射**：

```
若 EI ≤ EI_rest:      a = 40 · (EI − (EI_rest − 2σ_rest)) / (2σ_rest)      # 限制在 0–40
若 EI_rest < EI ≤ EI_focus: a = 40 + 35 · (EI − EI_rest)/(EI_focus − EI_rest)
若 EI > EI_focus:     a = 75 + 25 · (1 − exp(−(EI − EI_focus)/(2σ_focus)))   # 渐近至 100
```

设计上让静息态落在 40 分附近、专注态落在 75 分附近，上方用指数饱和避免"越用力分越高"的失控，下方用线性截断避免负值。

选线性而不选 logistic，是出于可解释性：玩家问"为什么我这次比上次低 5 分"，线性映射能给出"你的 β/(α+θ) 比值低了 0.12"这样的确定回答；logistic 的斜率随位置变化，解释起来更绕。代价是两端略微不够平滑，用指数饱和段补上。

### 18.5 平滑与质量控制

| 处理 | 参数 | 说明 |
|------|------|------|
| 中值滤波 | 窗长 3（0.75 s）| 去除孤立尖峰，不引入明显延迟 |
| 指数平滑 EMA | α = 0.25 | 时间常数约 1 s；高噪声环境可提至 0.4 |
| 限幅 | 单步变化 ≤ 8 分 | 防止单窗异常导致指标跳变 |
| 质量指数 SQI | 0–100，见下 | 低于 40 时暂停检定判定 |

SQI 由三项加权扣分构成：

```
SQI = 100 − 40·I_amp − 30·I_line − 30·I_flat
```

其中 I_amp 为幅值超限窗比例，I_line 为工频占比归一化值，I_flat 为平线通道比例，均归一化到 0–1。

SQI 是整个系统的"仪表盘"。它不只用于丢弃坏数据，更重要的是在界面上诚实地告诉玩家"现在信号不好"——这比让玩家以为自己突然不专注了要友善得多。

---

## 19 核心算法实现

### 19.1 状态机伪代码

```
参数：
  TH_ENTER, TH_EXIT        # 校准给出，含疲劳修正
  DWELL_IN  = 0.75 s
  DWELL_OUT = 0.60 s
  T_MIN     = 3.0 s
  T_MAX     = 12.0 s
  T_WARN    = 9.0 s
  T_COOL    = 1.5 s

state = IDLE
t_above = 0; t_below = 0
buf = []                     # (t, a, valid)
t_start = 0; invalid_time = 0

function on_sample(t, a, sqi):
    dt = t - last_t; last_t = t

    if sqi < 40:
        if state == ROLLING: invalid_time += dt
        return                                   # 低质量样本不参与任何判定

    switch state:
      case IDLE:
        if a >= TH_ENTER: t_above += dt else: t_above = 0
        if t_above >= DWELL_IN:
            state = ROLLING
            t_start = t; buf = []; invalid_time = 0
            emit("roll_start")

      case ROLLING:
        buf.append((t, a))
        if a < TH_EXIT: t_below += dt else: t_below = 0

        if t - t_start >= T_WARN: emit("roll_warning")

        if t_below >= DWELL_OUT:
            state = RELEASE; finalize(overload = false)
        elif t - t_start >= T_MAX:
            state = RELEASE; finalize(overload = true)

      case RELEASE:
        if t - t_release >= T_COOL: state = IDLE; t_above = 0; t_below = 0
```

要点说明：低质量样本用 `return` 直接跳过而不是当作低专注力，这是整个实现里最容易写错、代价最大的一行。若把 SQI 低的样本当 0 分处理，玩家只要稍微动一下就会被打断检定。

### 19.2 计分伪代码

```
function finalize(overload):
    T = t_last - t_start
    valid_ratio = 1 - invalid_time / T

    if valid_ratio < 0.60:
        emit("roll_void", reason="signal")
        state = IDLE; return                     # 作废，不消耗回合

    if T < T_MIN:
        emit("roll_fail", reason="too_short"); dice = 1
    else:
        N = len(buf)
        Q = mean( clamp((a - TH_EXIT) / (100 - TH_EXIT), 0, 1) for (_, a) in buf )
        D = clamp((T - T_MIN) / (T_MAX - T_MIN), 0, 1)
        S = 1 - clamp( std(a) / 10.0, 0, 1 )
        R = clamp((mean_last_1s(a) - TH_EXIT) / (TH_ENTER - TH_EXIT), 0, 1)

        P = 0.45*Q + 0.35*D + 0.12*S + 0.08*R
        dice = 1 + count(P >= t for t in [0.15, 0.30, 0.46, 0.62, 0.78])

        if overload: dice = min(dice, 5); fatigue += 15
        else:        fatigue += 0.6 * Q * T

    emit("roll_result", dice, Q, D, S, R, P, T, reason=diagnose(Q,D,S,R))
    state = RELEASE; t_release = now
```

`diagnose()` 取四个分量中相对最弱的一项生成归因文案：

```
若 D 最小 → "保持时间不足，试着在检定中多坚持两秒"
若 Q 最小 → "专注水平偏低，试着降低干扰后再开始"
若 S 最小 → "波动太大，比起用力，更需要稳住"
若 R 最小 → "收得太急，退出前再稳住一秒可以多拿一分"
```

归因文案是本项目"可学习性"原则的落地点。它把一次失败的检定转化为一条具体的改进建议。

### 19.3 工程实现要点

| 问题 | 处理 |
|------|------|
| 浮点比较的边界误差 | 阈值比较统一用 `>=` 且 P 保留 4 位小数，避免 0.4599999 落入下一档 |
| 时间戳漂移 | 用单调时钟（`time.monotonic`）计时，不用系统墙钟 |
| 缓冲增长 | buf 以 T_MAX 为上限预分配环形缓冲，避免长时间对局的内存增长 |
| 重复进入 | IDLE 状态下 t_above 在跌破阈值时必须清零，否则会累积历史 |
| 线程安全 | 采集线程与状态机线程通过队列传递，状态机单线程处理，避免加锁 |
| 配置热更新 | 参数集中在 config 对象，通过 WS 命令下发后原子替换引用 |

---

## 20 技术栈与工程结构

### 20.1 选型

| 层 | 技术 | 选择理由 |
|----|------|----------|
| 设备接入 | BrainFlow（多设备统一 API）、pylsl（LSL 流）、bleak（BLE 头环）| BrainFlow 一套接口覆盖 Cyton、Ganglion、Unicorn 等，避免为每块板写驱动；LSL 便于与实验室已有采集系统对接 |
| 信号处理 | NumPy、SciPy（signal、stats）| 滤波、Welch、统计均为现成实现，无需自己造 |
| 后端框架 | FastAPI + Uvicorn | 原生支持 WebSocket，异步模型适合"一路读信号、一路推前端"的并发形态 |
| 数据持久化 | SQLite（sqlite3 / SQLModel）| 零配置、单文件、便于随作业一起提交 |
| 前端框架 | React 18 + TypeScript + Vite | 类型安全，构建快；组件化适合棋盘这类结构化 UI |
| 状态管理 | Zustand | 轻量，避免 Redux 的样板代码 |
| 动效 | CSS 3D Transform + Framer Motion | 骰子用 CSS 3D 足够，无需引入 Three.js 这样的重依赖 |
| 图表 | Recharts | 结算面板的专注力曲线、分量条形图 |
| 音频 | Howler.js | 处理多音轨与音量控制 |
| 打包 | PyInstaller + 前端静态资源内嵌 | 单目录分发，双击启动 |

关于是否用 Unity：Unity 在游戏表现力与物理骰子上更强，LSL4Unity 也能对接脑电。但本项目的重心是信号链路与状态机，且需要频繁调试采集参数——在 Python 里改变量、看曲线、重跑，迭代速度远高于 Unity。因此本期选择 Web 技术栈，把 Unity 方案列入远期设想。

### 20.2 目录结构

```
focus-monopoly/
├── backend/
│   ├── app.py                 # FastAPI 入口、WS 路由
│   ├── config/
│   │   ├── default.yaml       # 全部算法与游戏参数
│   │   └── presets/           # strict / standard / lenient
│   ├── acquisition/
│   │   ├── base.py            # DeviceAdapter 抽象接口
│   │   ├── brainflow_dev.py   # 开源板实现
│   │   ├── headset_ble.py     # 消费级头环实现
│   │   └── simulator.py       # 模拟信号源（四种模式）
│   ├── processing/
│   │   ├── preprocess.py      # 滤波、重参考
│   │   ├── artifact.py        # 伪迹检测
│   │   ├── features.py        # 频带功率、EI、TBR
│   │   ├── normalize.py       # 0-100 映射
│   │   └── quality.py         # SQI
│   ├── bci/
│   │   ├── fsm.py             # 四阶段状态机
│   │   ├── scoring.py         # 四分量与骰点映射
│   │   ├── calibrate.py       # 两阶段校准
│   │   └── fatigue.py         # 疲劳模型
│   ├── game/
│   │   ├── board.py           # 棋格定义
│   │   ├── economy.py         # 交易、租金、抵押
│   │   ├── cards.py           # 卡牌效果
│   │   ├── ai.py              # AI 决策
│   │   └── engine.py          # 回合引擎（权威状态）
│   ├── storage/
│   │   ├── schema.sql
│   │   └── recorder.py
│   └── tests/
│       ├── test_fsm.py
│       ├── test_scoring.py
│       ├── test_artifact.py
│       └── fixtures/          # 20 段录制信号
├── frontend/
│   ├── src/
│   │   ├── pages/             # 校准、对局、结算、设置
│   │   ├── components/        # 棋盘、骰子、念力条、结算面板
│   │   ├── stores/
│   │   └── ws/                # 协议客户端
│   └── index.html
├── data/                      # 录制、导出、数据库
└── docs/
```

### 20.3 通信协议

前后端通过单条 WebSocket 连接（`/ws/game`），JSON 消息，服务端推送为主。

**下行（服务端 → 客户端）**

| 类型 | 频率 | 负载 |
|------|------|------|
| `hello` | 连接时 | 会话 ID、配置摘要、玩家列表 |
| `eeg` | 4 Hz | `{t, a, sqi, bands:{theta,alpha,beta}}` |
| `bci` | 状态变化时 + 4 Hz | `{phase, hold, p_live, th_enter, th_exit, warn}` |
| `roll` | 检定结束时 | `{dice, q, d, s, r, p, duration, reason, overload, valid}` |
| `game` | 状态变化时 | 完整或增量游戏快照 |
| `event` | 事件发生时 | 卡牌、缴费、破产等提示 |
| `calib` | 校准时 | `{stage, progress, samples}` |
| `error` | 异常时 | `{code, message}` |

**上行（客户端 → 服务端）**

| 类型 | 负载 |
|------|------|
| `cmd` | `{type: "buy"|"skip"|"build"|"mortgage"|"end_turn"|"use_item"|"abort_roll", payload}` |
| `calib_start` / `calib_stop` | `{}` |
| `set_mode` | `{mode: "live"|"replay"|"simulate", source?}` |
| `set_config` | `{key, value}` |

上行消息全部带客户端序号，服务端做幂等去重，防止重复点击导致重复购买。这是回合制游戏里一个看似琐碎但经常出问题的地方。

---

## 21 数据模型

四张主表，覆盖从校准到对局的全过程，直接支撑报告中的结果分析。

```sql
CREATE TABLE session (
  id            TEXT PRIMARY KEY,
  subject_code  TEXT,              -- P01, P02 匿名编号
  device        TEXT,              -- 设备类型
  mode          TEXT,              -- live / replay / simulate
  started_at    TEXT,
  ended_at      TEXT,
  config_json   TEXT               -- 本次使用的完整参数快照
);

CREATE TABLE calibration (
  id          INTEGER PRIMARY KEY,
  session_id  TEXT REFERENCES session(id),
  rest_mean   REAL, rest_std  REAL,
  focus_mean  REAL, focus_std REAL,
  th_enter    REAL, th_exit   REAL,
  quality     TEXT,                -- pass / lenient / uncalibrated
  created_at  TEXT
);

CREATE TABLE roll_event (
  id          INTEGER PRIMARY KEY,
  session_id  TEXT REFERENCES session(id),
  turn_no     INTEGER,
  t_start     REAL, t_end     REAL,
  duration    REAL,
  q REAL, d REAL, s REAL, r REAL, p REAL,
  dice        INTEGER,
  valid       INTEGER,             -- 0 作废 / 1 有效
  overload    INTEGER,
  sqi_mean    REAL,
  reason      TEXT,
  curve_json  TEXT                 -- 检定期间的专注力序列，用于回放
);

CREATE TABLE turn_event (
  id          INTEGER PRIMARY KEY,
  session_id  TEXT REFERENCES session(id),
  turn_no     INTEGER,
  player      TEXT,                -- human / ai_1 ...
  dice        INTEGER,
  pos_from    INTEGER, pos_to    INTEGER,
  cash_delta  REAL,
  action      TEXT,                -- buy / build / pay / card / bankrupt
  fatigue     REAL,
  ts          TEXT
);
```

`roll_event.curve_json` 存的是压缩后的浮点数组（约 50 个点），体积可控，价值很高——它让"回看这次检定"成为可能，也是事后分析"玩家在什么形态下拿到 6 点"的唯一依据。

导出时生成两个 CSV：`rolls.csv`（每次检定一行）与 `turns.csv`（每回合一行），可直接进 Excel 或 Python 做统计。

---

## 22 开发里程碑

按 8 周计划，每周末有可演示的产物。这条原则很重要：**任何一周都不能以"还在写底层"结束**，否则进度不可见、风险不可控。

| 周次 | 目标 | 交付物 | 验收 |
|------|------|--------|------|
| W1 | 环境与骨架 | 仓库结构、配置加载、模拟信号源、WS 通道打通、设备连通性验证 | 前端能收到模拟信号并画出曲线 |
| W2 | 信号管线 | 预处理、伪迹检测、特征提取、SQI 完整实现；离线脚本可跑录制数据 | 对 20 段录制数据输出稳定指标，伪迹段被正确剔除 |
| W3 | 指标与校准 | 专注力归一化、两阶段校准、阈值计算、宽容模式 | 两名被试跑校准，阈值差异可见；跳过校准可用默认值 |
| W4 | 状态机与计分 | 四阶段 FSM、四分量计分、超时与作废、归因文案 | 单测覆盖全部转移；回放数据下骰点可复现 |
| W5 | 游戏核心 | 棋盘、经济、卡牌、回合引擎、胜利判定 | 纯键盘模式可完整打完一局（不接脑机）|
| W6 | 前端与表现 | 棋盘 UI、骰子动效、念力条、结算面板、音效 | 端到端跑通，延迟达标，可答辩级别演示 |
| W7 | 整合与调参 | AI 对手、疲劳系统、参数调优、被试测试第一轮 | 3 名被试完成测试，收集主观反馈 |
| W8 | 收尾 | Bug 修复、数据导出、演示预案、报告撰写 | 验收标准五条全部通过 |

关键路径是 W2–W4（信号链路），这一段决定项目能否成立。因此 W1 就要求打通 WS 与模拟源，让前后端可以并行开发——前端在 W2 阶段用模拟数据做 UI，不等待后端。

若设备到位延迟，W2–W3 可先用录制数据与模拟源完成算法验证，设备到位后只替换 L1 层，不影响后续进度。这是双轨设计的直接收益。

---

## 23 测试方案

### 23.1 三级测试

| 级别 | 对象 | 方法 | 通过标准 |
|------|------|------|----------|
| 单元测试 | 状态机、计分、经济结算、卡牌效果 | pytest，覆盖边界与非法输入 | 覆盖率 ≥ 70%，全部通过 |
| 集成测试 | 采集→处理→指标→状态机→游戏 | 用录制信号跑完整链路，断言最终骰点 | 20 段固定数据结果完全一致 |
| 现场测试 | 真实设备 + 真人 | 打标法测延迟、断连测试、伪迹注入 | 见 23.3 |

### 23.2 状态机的测试用例设计

状态机是最容易出隐蔽 bug 的地方，需要构造针对性序列：

| 用例 | 输入序列 | 期望 |
|------|----------|------|
| 正常检定 | 30 → 70 保持 5 s → 40 | 有效检定，T ≈ 5 s，骰点 ≥ 3 |
| 阈值抖动 | 在 θ_enter ± 3 之间抖动 10 s | 不进入 ROLLING |
| 短暂跌落 | 70 保持 3 s → 升至 45（介于两阈值之间）→ 回 70 | 检定不中断 |
| 有效退出 | 70 保持 4 s → 降至 40 保持 1 s | 正常落骰 |
| 超时 | 70 保持 15 s | 12 s 时落骰，骰点 ≤ 5，疲劳增加 |
| 过短 | 70 保持 1 s → 降至 40 | 骰点 1，标注"蓄力不足" |
| 信号丢失 | 70 保持 3 s → SQI 20 持续 2 s | 检定作废，回合不消耗 |
| 边界值 | 恰好 3.0 s | 有效（T ≥ T_MIN）|

### 23.3 现场测试指标

| 指标 | 测量方法 | 目标 |
|------|----------|------|
| 感知延迟 | 向管线注入阶跃信号，记录界面变化时间戳，差值即延迟 | ≤ 650 ms |
| 误触发率 | 静息状态静坐 5 分钟，统计非预期检定次数 | ≤ 1 次/分钟 |
| 检定成功率 | 正常专注下完成有效检定的比例 | ≥ 85% |
| 断连恢复 | 拔线 3 s / 10 s / 30 s 后恢复 | 10 s 内自动恢复，其余可手动重连 |
| 长时稳定 | 连续运行 2 小时 | 无崩溃、无内存增长 |

---

## 24 用户实验与评估

课程作业的说服力很大程度来自"有没有做实验"。本节给出可执行的小规模实验方案。

### 24.1 实验设计

- **被试**：6–10 名同学，无脑机接口使用经验，视力正常，无神经系统疾病史。
- **设计**：被试内设计，每人完成三种条件下的对局（各 10 回合）。
- **条件**：
  - C1 脑机条件：本系统，用专注力掷骰。
  - C2 按键条件：改为按住空格蓄力，按住时间决定骰点（去除脑机环节，保留"蓄力—释放"结构）。
  - C3 随机条件：标准均匀骰。
- **顺序**：拉丁方平衡，消除学习效应。
- **任务**：每条件下完成 10 回合，记录全部检定数据。

### 24.2 测量指标

| 类别 | 指标 | 工具 |
|------|------|------|
| 行为 | 骰点均值、方差、分布 | 系统日志 |
| 行为 | 有效检定率、平均检定时长 | 系统日志 |
| 主观 | 系统可用性 | SUS 量表（10 题）|
| 主观 | 认知负荷 | NASA-TLX（6 维）|
| 主观 | 心流体验 | FSS 心流量表 |
| 主观 | 自评专注度（每次检定后 1–7 分）| 内置弹窗 |
| 生理 | 校准得到的 θ_enter、专注峰值 | 系统记录 |

### 24.3 研究假设

| 编号 | 假设 | 分析方法 | 预期 |
|------|------|----------|------|
| H1 | 脑机条件下骰点与玩家自评专注度正相关 | Spearman 相关 | ρ > 0.5，p < 0.05 |
| H2 | 玩家能主动调控骰点，而非纯随机 | 骰点方差与随机条件的比较（Levene 检验）| 方差显著更小（说明有控制）|
| H3 | 脑机条件比随机条件更有沉浸感 | FSS 配对 t 检验 | 显著更高 |
| H4 | 脑机条件负荷高于按键条件 | NASA-TLX 配对比较 | 显著更高（诚实报告代价）|
| H5 | 系统可用性达可接受水平 | SUS 均值 | > 70 |

H4 是刻意设置的"不利假设"。主动报告脑机接口带来的额外负荷，反而比只报告优势更可信，也更符合工程实际。答辩时这一点通常能加分。

### 24.4 数据分析与呈现

- 骰点分布用直方图对比三种条件，直观展示"脑机条件下分布更集中且右偏"。
- 绘制"自评专注度 vs 实际骰点"散点图并拟合，验证 H1。
- 绘制单次检定的专注力曲线（叠加阈值线），展示典型成功与失败案例的形态差异。
- 个体差异用箱线图呈现各被试的均值与离散度，讨论阈值个性化的必要性。

---

## 25 风险与应对

| 风险 | 可能性 | 影响 | 应对措施 |
|------|--------|------|----------|
| 设备不到位或损坏 | 中 | 高 | 模拟信号源 + 录制回放，保证开发与演示可继续；路线 A 低成本兜底 |
| 信号质量差，检定频繁作废 | 高 | 高 | 伪迹检测 + SQI 门槛 + 宽容模式 + 降低 T_min；必要时改用只做"相对变化"判定 |
| 个体差异大，部分人无法达标 | 高 | 中 | 两阶段校准 + 阈值个性化 + 宽容模式；极端情况下允许手动下调难度 |
| 玩家学不会，体验挫败 | 中 | 中 | 教学关 + 渐进阈值 + 归因反馈；第一局新手保护 |
| 进度延期 | 中 | 高 | 优先保 P0；砍 P2（回放、双人、AI 风格）；W8 留作缓冲 |
| 现场演示失败 | 中 | 高 | 演示模式预录 + 双设备备份 + 录屏视频兜底 |
| 伪迹被误判为专注 | 中 | 中 | 多通道伪迹检测 + 高频占比约束 + 咬牙测试专项验证 |
| 疲劳导致后期体验崩塌 | 中 | 中 | 疲劳系统本身即设计的一部分；休息格、咖啡因道具、时长提示 |

---

## 26 附录

### 26.1 参数总表

| 参数 | 默认值 | 范围 | 作用 |
|------|--------|------|------|
| f_s（原始采样率）| 250 Hz | 125–500 | 开源设备 |
| f_eval（特征更新率）| 4 Hz | 1–10 | 状态机与 UI 更新 |
| 带通 | 0.5–45 Hz | — | 预处理 |
| 陷波 | 50 Hz | 45–65 | 工频 |
| 窗长 | 1.0 s | 0.5–2.0 | 频谱估计 |
| 步长 | 0.25 s | 0.1–0.5 | 更新粒度 |
| θ_enter | 校准值 | 30–85 | 进入阈值 |
| θ_exit | 校准值 | 20–75 | 退出阈值 |
| Δθ 最小值 | 8 | 6–20 | 迟滞带 |
| t_dwell_in | 750 ms | 300–1500 | 进入确认 |
| t_dwell_out | 600 ms | 300–1200 | 退出确认 |
| T_min | 3.0 s | 2.0–6.0 | 最短有效检定 |
| T_max | 12.0 s | 8–20 | 超时上限 |
| T_warn | 9.0 s | — | 预警时间 |
| T_cool | 1.5 s | 0.5–3.0 | 冷却 |
| w_Q / w_D / w_S / w_R | 0.45 / 0.35 / 0.12 / 0.08 | 和 = 1 | 分量权重 |
| σ_ref | 10 | 5–20 | 稳定性归一化 |
| SQI 门槛 | 40 | 20–60 | 有效样本判定 |
| EMA α | 0.25 | 0.15–0.50 | 平滑强度 |
| 疲劳衰减 | 25 / 回合 | 10–40 | 恢复速率 |
| 疲劳阈值增益 | 15 | 0–25 | 满疲劳时的阈值提升 |

### 26.2 骰点映射速查

| P 值 | 骰点 | 典型场景 |
|------|------|----------|
| 小于 0.15 | 1 | 几乎没进入状态 |
| 0.15–0.30 | 2 | 短暂进入，迅速掉出 |
| 0.30–0.46 | 3 | 中等专注，时长一般 |
| 0.46–0.62 | 4 | 良好专注且保持稳定 |
| 0.62–0.78 | 5 | 高水平、长保持、波动小 |
| ≥ 0.78 | 6 | 四项俱佳 |

### 26.3 参考文献

1. Pope A T, Bogart E H, Bartolome D S. Biocybernetic system evaluates indices of operator engagement in automated task. Biological Psychology, 1995, 40(1–2): 187–195.
2. Klimesch W. EEG alpha and theta oscillations reflect cognitive and memory performance: a review and analysis. Brain Research Reviews, 1999, 29(2–3): 169–195.
3. Freeman F G, Mikulka P J, Prinzel L J, Scerbo M W. Evaluation of an adaptive automation system using three EEG indices with a visual tracking task. Biological Psychology, 1999, 50(1): 61–76.
4. Lécuyer A, Lotte F, Reilly K T, et al. Brain-computer interfaces, virtual reality, and videogames. Computer, 2008, 41(10): 66–72.
5. Nijholt A. Competing and collaborating with BCI games. International Journal of Autonomous and Adaptive Communications Systems, 2015, 8(2–3): 167–183.
6. Lotte F, Jeunet C, et al. Towards artificial learning companions for BCI user training. 2018.
7. Schalk G, McFarland D J, Hinterberger T, et al. BCI2000: a general-purpose brain-computer interface system. IEEE Trans Biomed Eng, 2004, 51(6): 1034–1043.
8. Kothe C A, Makeig S. BCILAB: a platform for brain-computer interface development. Journal of Neural Engineering, 2013, 10(5): 056014.
9. Brooke J. SUS: A quick and dirty usability scale. Usability Evaluation in Industry, 1996.
10. Hart S G, Staveland L E. Development of NASA-TLX: Results of empirical and theoretical research. Human Mental Workload, 1988.
11. BrainFlow Documentation. https://brainflow.readthedocs.io
12. Lab Streaming Layer (LSL). https://github.com/sccn/labstreaminglayer

---

## 结语

这个项目的技术难度并不在某一处特别深的地方——滤波是标准滤波，频带比值是教科书指标，状态机也不复杂。它真正的难点在于**把一条又慢又吵又因人而异的信号，驯化成一件手感可接受的交互设备**。

本文档给出的全部设计，本质上是围绕这一点的三次妥协与三次补偿：用双阈值补偿信号抖动，用四分量计分补偿单一指标的贫瘠，用校准与宽容模式补偿个体差异。而把这些妥协诚实地写进规则、写进界面、写进报告，而不是藏起来假装系统很准——这大概才是一个脑机接口项目应有的样子。

