# USO Weekly 自动期权交易系统设计文档（v1）

- **日期**：2026-12-08
- **状态**：待确认（Reviewed — Ready for Approval）
- **拟建项目目录**：`~/projects/uso-weekly`（独立 Git 仓库，并配套对 `~/projects/schwab-gateway` 与 `~/projects/schwab-client` 做最小只增式期权链扩展）

---

## 1. 背景与目标（Intent & Why）

基于对 USO 过去 5 年（2021-12 ~ 2026-12，1,260 个交易日）日线数据的验证，单一零调参规则 **「周三收盘价 < 上周五收盘价」** 在周四做多方向具备跨周期统计优势（5 年胜率 63.4%、均涨 +0.64%、`p = 0.0024`；在 2025 最差逆风年通过当周虚值 `Bull Put Spread` 拿到周五到期依然保持正收益与 `< 1R` 回撤）。

本系统的目标是把这套**纯规则驱动（Rule-based）、低频周度节奏**的 USO 期权策略，做成一个类似 `gng-5m` 风格的独立本机自动化系统：每周按美股交易时钟自动判定信号、拉取真实期权链选腿与算手数、挂限价单执行、监控提前止盈与周五尾盘防 Pin Risk 强平，并提供独立原生桌面 UI 进行全参数调节、实时监控与复盘。

### 目标（Goals）
1. **独立程序 + 独立守护进程**：`systemd --user` 常驻后台服务负责调度、行情/期权链拉取、状态机流转、下单与平仓监控；关闭 UI 窗口不影响自动交易。
2. **独立原生桌面 UI**：Python + GTK4 原生桌面应用（与 `gng-5m` 视觉与启动习惯一致），提供本周实时状态、持仓监控、历史周度复盘与累计 R 曲线、全量可调参数面板与一键历史回测。
3. **全参数可调**：运行模式（观察/模拟/实盘）、信号过滤、策略类型（`Bull Put Spread` / `Long Call`）、选腿方式（百分比偏移或 Delta）、1R 风险预算、流动性过滤、追价限价规则、提前止盈/止损/强制平仓时间、连亏熔断全部可在 UI 内修改并即时校验生效。
4. **回测、模拟盘、实盘同核**：纯函数策略内核零 I/O，确保 UI 内参数试算/5 年回测与实盘决策逻辑 100% 一致。
5. **严格幂等与防呆**：SQLite 周度状态机 + 启动/周期券商对账 + 内置美股假日与半日市日历，杜绝重复下单、市价乱扫单、半日市忘平仓引发的指派风险。

### 非目标（Non-Goals — v1 明确不做）
- **不支持多标的 / 任意 ETF**：v1 专注 `USO` 单一标的，不引入多品种组合保证金与并发仓位冲突复杂度。
- **不做周一做空 Put 腿**：周一连跌属于近期阶段性 Regime（上半年方向相反），留作 v2 可选插件。
- **不做高频行情采集 / OCR / TradingView Webhook**：本策略是低频周度时钟驱动，不引入分钟级采集或外部公网入口。
- **不直持 Schwab OAuth 凭据**：所有券商交互严格经本机 `schwab-gateway`（`127.0.0.1:8791`）完成。
- **不支持多账户路由**：v1 绑定单一 Schwab 账户（配置 `account_hash` 或自动取 `/accounts` 唯一/默认账户）。

### 反目标（Anti-Goals — 即使程序能跑也视为失败）
- 重启电脑、断网重连或重复点击按钮导致**同一周重复开仓**。
- 在期权流动性差/买卖价差过宽时**盲发市价单**造成严重滑点。
- 遇到黑五等**半日市（13:00 ET 收盘）**却按 15:35 ET 平仓导致持仓过收盘引发 Pin Risk / 意外行权指派。
- 在 `DRY_RUN` 或 `PAPER` 模式下向券商发送真实委托。
- 破坏 `schwab-gateway` 或 `gng-5m` 现有的股票/期货交易能力。

---

## 2. 既有底座约束与必须补齐的网关扩展

经检查本机 `~/projects/schwab-gateway` 与 `~/projects/schwab-client` 现状：
- `schwab-gateway` 已有 `POST /order`、`POST /preview`、`DELETE /order`、`GET /orders`、`GET /positions`、`GET /accounts`、`GET /bars`、`GET /quote`，且 `POST /order` 与 `POST /preview` 已透传多腿 `orderLegCollection` 及 `assetType: "OPTION"`。
- 但缺少以下 **3 项小而明确的只增式能力**，需作为前置步骤补齐（同步补单测，零破坏现有功能）：
  1. **`schwab-gateway` 新增只读 `GET /chains`**：
     - 在 `client.py` 的 `ALLOWED_PATHS` 增加 `"/chains"`。
     - 在 `server.py` 新增 `GET /chains`，白名单校验并转发参数（`symbol`, `contractType`, `strikeCount`, `includeUnderlyingQuote`, `strategy`, `fromDate`, `toDate`, `expMonth`, `optionType`, `range`）至 Schwab `/marketdata/v1/chains`，走既有鉴权、Singleflight 与限流保护。
  2. **`schwab-gateway` 白名单兼容 OCC 期权代码**：
     - 在 `settings.py` 的 `matched_entry()` 识别标准 21 字符 OCC 期权格式（`^([A-Z]{1,6})\s+\d{6}[CP]\d{8}$`），提取底层根标的（如 `USO   261211P00136000` → `USO`）匹配白名单；同时在 `server.py` 的 `/quote` 参数校验允许合法 OCC 期权代码（含空格）查询实时报价。
     - 实盘前需由用户在 `schwab-gateway` 监控页将 `"USO"` 加入白名单并开启总闸；`uso-weekly` UI 会在顶部与自检页实时显示网关白名单与总闸状态。
  3. **`schwab-client` 增加期权链与期权订单构造辅助**：
     - `gateway.py` / `gateway_trading.py` 增加 `get_option_chain(...)`。
     - `orders.py` 新增标准 Schwab JSON 构造器：
       - `vertical_put_credit_spread_open(short_sym, long_sym, qty, net_credit, duration="DAY")`（`orderStrategyType="SINGLE"`, `complexOrderStrategyType="VERTICAL"`, `orderType="NET_CREDIT"`, `SELL_TO_OPEN` + `BUY_TO_OPEN`, `assetType="OPTION"`）
       - `vertical_put_credit_spread_close(short_sym, long_sym, qty, net_debit, duration="DAY")`（`orderType="NET_DEBIT"`, `BUY_TO_CLOSE` + `SELL_TO_CLOSE`）
       - `option_single_limit_order(symbol, instruction, qty, limit_price, duration="DAY")`（用于 `Long Call` 的 `BUY_TO_OPEN` / `SELL_TO_CLOSE`）。

---

## 3. 备选方案与已定决策（Approaches）

| 维度 | 考虑过的方案 | 已选方案与理由 |
| :--- | :--- | :--- |
| **独立 UI 形态** | A. Python + GTK4 原生桌面窗口<br>B. 本机 Web 服务 + 浏览器单页 UI | **选 A（GTK4 原生桌面窗口）**。与用户日常使用的 `gng-5m` 保持完全一致的原生桌面体验、图标启动与浅色主题，无浏览器标签杂乱。 |
| **后台运行架构** | A. 独立 `systemd --user` 后台守护进程 + 独立 GTK4 UI 客户端<br>B. 单体桌面进程（关窗即停） | **选 A（后台服务 + 前端 UI 分离）**。关掉桌面窗口不影响周三尾盘自动开仓与周五尾盘自动平仓，也支持开机自启。 |
| **v1 策略范围** | A. USO 专属（Bull Put Spread + Long Call）<br>B. 任意多 ETF + 周一做空 Put | **选 A（USO 专属 v1）**。先将经 5 年验证的 USO 核心多头流程打磨至高可靠，避免多标的并发与阶段性 Regime 过早引入复杂度。 |
| **进程间通信（IPC）** | A. 本机 HTTP + SSE（`127.0.0.1:8795` + 本地 `0600` token）<br>B. Unix Domain Socket 自定义协议 | **选 A（本机 HTTP + SSE，系统默认决策）**。与 `schwab-gateway` / `gng-5m` 同构，便于 curl 调试、健康检查、单测和未来接 CLI/通知脚本。 |

---

## 4. 系统详细设计

### 4.1 目录、文件与服务规范
- 项目代码：`~/projects/uso-weekly/`
- 配置目录：`~/.config/uso-weekly/`（权限 `0700`）
  - `settings.json`（`0600`）：所有用户可调策略与执行参数
  - `daemon.json`（`0600`）：本机守护进程监听端口（默认 `8795`）与自动生成的随机 Bearer Token
- 运行数据目录：`~/.local/share/uso-weekly/`（权限 `0700`）
  - `uso_weekly.sqlite3`（WAL 模式）：周度状态机、委托审计、行情/期权链快照、事件日志
- 系统入口：
  - `systemd --user` 服务：`~/.config/systemd/user/uso-weekly-daemon.service`（随登录自启、崩溃自动重启 `Restart=on-failure`）
  - 桌面快捷方式：`~/.local/share/applications/io.github.usoweekly.desktop`
  - 终端入口：`~/.local/bin/uso-weekly`（启动 GTK4 UI）、`~/.local/bin/uso-weekly-daemon`（启动后台服务）

### 4.2 模块拆分（`uso_weekly/`）
1. `config.py`：强类型 `Settings` dataclass、默认值、范围校验、原子读写 `settings.json`。
2. `calendar.py`：美股 NYSE 交易日历（识别周末、美国法定股市假日及半日市 13:00 ET 收盘），提供“上一周最后一个交易日”“本周三/周四/周五有效收盘时间”“是否跳过假日周”判定。
3. `engine.py`（**纯函数策略内核，零 I/O**）：
   - `evaluate_signal(bars, live_price, settings)` → 输出 `SignalDecision`（基准价 `prev_fri_close`、当前价、涨跌幅、是否触发及原因）。
   - `select_contracts(chain_snapshot, spot, target_expiry, settings)` → 根据策略类型（`bull_put_spread` / `long_call`）和选腿方式（百分比偏移或 Delta）筛出候选合约：
     - **宽度钳位规则（设计默认决策）**：先选最接近 `short_offset_pct`（或 `short_target_delta`）的上市行权价作为短腿，再在满足 `[min_spread_width_usd, max_spread_width_usd]` 的上市行权价中选最接近 `long_offset_pct`（或 `long_target_delta`）的长腿（避免 USO 价格较低时因 `-1%/-4%` 略小于 `$2` 而误跳过）。
     - **流动性与质量门槛（严格跳过）**：若选定合约不满足 `bid > 0`、`max_bid_ask_pct`、`min_open_interest`、`min_credit_usd`、`min_return_on_risk_pct`，则直接跳过本周（`SKIPPED_LIQUIDITY` / `SKIPPED_LOW_CREDIT`），不自动偏移到其它陌生行权价。
   - `compute_sizing(contract_plan, account_nlv, settings)` → 按 1R 公式计算手数：`contracts = min(max_contracts, floor(risk_budget_usd / max_risk_per_contract))`。若 `< 1` 则明确返回 `SKIPPED_BUDGET_TOO_SMALL`，**绝不向上取整突破风险上限**。
     - **1R 统一口径（设计默认决策）**：`risk_budget_usd` 为下单前预算上限；开仓后的 **`1R` 统一定义为实际头寸的最大理论亏损（`contracts × max_risk_per_contract`）**，用于 `stop_loss_r`、周度已实现 R、累计 R 曲线与回测（避免 1 手实际最大亏损 `$300` 在 `$500` 预算下永远无法触发 `0.75R` 止损）。
   - `evaluate_exit(position_state, current_quote, now_et, session_close_et, settings)` → 判定是否触发提前止盈、可选止损或定时强制平仓：
     - **触发定价口径（设计默认决策）**：`profit_take_pct`、`profit_take_residual_usd`、`stop_loss_r` 均按组合 **Mid/Mark** 触发（防瞬时宽点差误触发），且仅在报价有效（非过期、买一/卖一正常）时评估；其中 `profit_take_pct` 与 `profit_take_residual_usd` 仅作用于 `Bull Put Spread`，`Long Call` 按周四尾盘强平 + 可选 `stop_loss_r` 离场。
   - `run_backtest(daily_bars, settings)` → 复用相同信号与 1R 口径供 UI 内一键跑本地 5 年 CSV（`~/market-data/bars/USO_daily1_*.csv`）参数对比：
     - **日线 BS 近似口径（设计默认决策）**：`IV = clamp(20日实现波动率 × iv_hv_multiplier, 0.20, 0.95)`（弹窗内可切换 `1.00` 公允定价 / `1.10` 含波动率溢价，默认 `1.10`），`r = 4.5%`，单腿滑点 `0.04% × 现价`；日线回测自动旁路缺失的盘口流动性过滤（OI / Bid-Ask），保留宽度/最小权利金/最小回报比过滤，并在界面明确标注「日线 Black-Scholes 理论近似回测」。
4. `store.py`：SQLite 持久化层，包含 4 张表：
   - `week_cycles`：主键 `(symbol, iso_year, iso_week, mode)`，记录周状态、基准价、触发结论、选中合约、开平仓均价、已实现盈亏（美元 & R）。
   - `order_attempts`：每次发单/改价/撤单/成交明细、Schwab `orderId`、原因码。
   - `snapshots`：周三评估与离场时的 USO 报价及关键期权链片段（JSON），支持事后复盘回放。
   - `events`：带级别（INFO/WARN/ERROR）的结构化事件流，实时推送给 UI。
5. `executor.py`：
   - 对接 `schwab-client` 与 `schwab-gateway`。
   - **限价单追价器（禁止盲发市价单）**：
     - 初始挂 `Mid`（按 `$0.01` 步长向有利或中性方向取整，支持配置 `initial_price_offset`）。
     - 每隔 `chase_interval_sec`（默认 15s）查单状态；未成交则撤旧单并向自然价（买单加价 / 卖单减价）步进 `chase_step_usd`（默认 `$0.01`），最多不超过 `max_chase_usd` 或 `max_slippage_pct`。
     - **开仓超时**（超过 `entry_timeout_sec` 默认 180s 或临近收盘前 2 分钟）：撤单并标记 `SKIPPED_UNFILLED`，本周不再自动追单。
     - **盘中非强平离场超时（设计默认决策）**：提前止盈或止损单若追价超时未成交，撤单并进入 **60 秒冷却期**后在下个周期重新评估（止损单追价上限放宽至对手盘自然价）。
     - **强平兜底（已确认：允许单腿退化防卡单）**（周五尾盘 15:35 ET / 周四尾盘 15:45 ET / 用户一键平仓）：
       - 优先发送标准 2 腿 `NET_DEBIT` 组合平仓单，允许使用更宽的 `exit_max_chase_usd`。
       - **无买盘长腿自动退化**：若监控发现保护长腿 Put 的 `Bid == $0.00` 或至收盘前 10 分钟（常规 `15:50 ET` / 半日市 `12:50 ET`）2 腿组合单仍未成交，自动撤掉组合单并退化为**单腿 `BUY_TO_CLOSE` 买平空头 Put**，消除被指派风险；成交后将周状态记为 `SHORT_CLOSED_LONG_EXPIRING`（0 价长腿自然到期作废，不视作对账异常）。
       - 若距收盘仅剩 5 分钟仍未成交，持续跟随对手盘自然价限价重挂（上限不超过价差宽度，不发无保护市价单）；若至 `15:59 ET`（半日市 `12:59 ET`）仍未成交则置入 `ERROR_PAUSED` 并触发最高级别桌面告警。
   - **运行模式切换与持仓生命周期解耦（设计默认决策）**：
     - 已有活跃 `LIVE` 仓位（`ENTERING` / `OPEN` / `CLOSING`）期间，允许在 UI 中切换 `settings.mode` 为 `DRY_RUN`/`PAPER`（仅作用于**后续新开仓**），后台守护进程**必须继续监控并自动平掉已开的 `LIVE` 仓位**，绝不遗弃实盘持仓。
     - 周三评估窗口启动/结束后才将模式切到 `LIVE`，系统**绝不回溯补单**（仅能通过用户显式点击 `[手动执行]` 或等到下周三自动触发）。
   - **手动执行 `[手动执行]`（`POST /actions/enter-now`）边界（设计默认决策）**：
     - 点击时实时重拉报价与期权链并弹出确认框（携带短有效期 `plan_hash`，防过期报价误成交）。
     - 允许覆盖：评估时间窗口、信号过滤（`Wed < PrevFri`）、`paused` / 连亏熔断暂停态，以及本周此前失败的 `SKIPPED_*`（如 `SKIPPED_UNFILLED` / `SKIPPED_LIQUIDITY`）重来。
     - **仍强制锁死**：本周同模式若已进入 `ENTERING` / `OPEN` / `CLOSING` / `CLOSED` 则硬拒绝（防一周双倍仓位）；依然强校验 `max_contracts` 硬上限与网关总闸/白名单。
   - 支持 3 种模式：
     - `DRY_RUN`：完整跑信号、拉链、选腿、算手数（可选调 `/preview`），记录 `week_cycles`，不发真实单。
     - `PAPER`：按当时真实期权链的 Mid/自然价记录虚拟成交，并在持仓期按真实链持续盯市计算虚拟止盈/强平与累计 R 曲线。
     - `LIVE`：通过 `schwab-gateway` 下真实单。
6. `daemon.py`：
   - 独立常驻进程（`asyncio` 事件循环），内含两大部分：
     - **调度与状态机循环**：
       - **精确 OCC 合约对账与外部干预（已确认）**：启动时及每周期仅按 `week_cycles` 中记录的**精确 OCC 合约代码**核对 `schwab-gateway` 的 `/orders` 与 `/positions`，**完全忽略同账户内用户手动交易的其它行权价/到期日 USO 期权**，互不干扰。
         - 若用户提前在 Schwab/TOS 中手动干净平掉了系统追踪的合约（双腿归零，或仅剩 `SHORT_CLOSED_LONG_EXPIRING` 中的到期长腿），系统自动记为 `CLOSED_EXTERNALLY`（尽力从 `/orders` 同步实际成交价入账并纳入统计），发送桌面通知，且**下周照常自动运行**。
         - 仅当出现**不一致的部分异常**（如空头腿仍在但保护长腿消失、或持仓手数与系统记录不符）时，才进入 `ERROR_PAUSED` 暂停并告警。
       - 非交易时段低频休眠（每 60s 检查时钟）；临近周三评估窗口、持仓监控期间（盘中每 30s 检查一次报价与止盈/止损/强平条件）按设定节拍运行。
       - 假日周默认策略：若周三或周四为美股假日（如感恩节），自动标记 `SKIPPED_HOLIDAY`；若周五为假日（如 Good Friday），`Bull Put Spread` 默认跳过（可在设置里开关），`Long Call` 照常在周四尾盘平仓；若周三或周五为 13:00 ET 半日市，所有定时点自动按收盘前偏移分钟数提前（如收盘前 15 分钟评估、收盘前 25 分钟强平）。
     - **本机控制 API（`127.0.0.1:8795`）**：
       - `GET /health`、`GET /state`（本周卡片 + 持仓 + 网关自检）、`GET /events`（SSE 实时推送）
       - `GET /settings`、`PUT /settings`（校验后热生效，不重启服务）
       - `GET /history`（历史周记录 + 统计指标 + 累计 R 序列）
       - `POST /actions/evaluate-now`（手动立即拉链试算）、`POST /actions/preview`（调用 Schwab `/preview`）、`POST /actions/enter-now`（手动确认开仓）、`POST /actions/close-now`（一键平仓）、`POST /actions/pause` / `resume`、`POST /actions/backtest`（用当前参数跑本地 CSV 回测）。
7. `ui/`（GTK4 原生桌面前端，`io.github.usoweekly`）：
   - 纯前端客户端，连接 `127.0.0.1:8795`；若打开 UI 时发现后台服务未运行，顶部弹出醒目提示并提供一键启动按钮（`systemctl --user start uso-weekly-daemon.service`）。
   - **主界面结构**：
     - **顶部工具栏**：网关灯（已连/未授权/USO未加白名单/总闸关闭） · 运行模式切换（切至 `LIVE` 弹出二次确认框并校验网关总闸） · 下次关键时间倒计时 · `[暂停/恢复]` · `[一键平仓]`（红色危险按钮，带确认）。
     - **本周核心卡片（常驻上方）**：上周五收盘基准价 vs USO 实时价与涨跌幅 · 触发判定徽章 · 拟选/已持期权合约明细（行权价、到期日、实时 Bid/Ask、净收权利金/权利金成本、1R 预算与手数） · 5 步状态进度条 · 操作区 `[立即试算]` `[Schwab 预演]` `[手动执行]`。
     - **下方 4 个 Tab**：
       1. **持仓与委托**：当前仓位实时市值、已赚/最大盈利占比进度条（如已收 78%）、距止盈线/强平时间状态、本周委托与追价记录表。
       2. **历史复盘 & 曲线**：模式筛选（`LIVE` / `PAPER` / `DRY_RUN`）、汇总 KPI（胜率、累计 R、最大回撤 R、PF、连亏计数）、原生 Cairo 绘制的累计 R 曲线图 + 每周明细表。
       3. **策略设置**：按 5 组折叠/分栏展示全部参数（见下节），带输入校验、恢复默认、保存热生效、以及 **[用当前参数跑 5 年历史回测]** 按钮（结果弹窗展示 5Y/2Y/2025/2026 指标）。
       4. **事件日志 & 诊断**：实时滚动日志 + 网关/账户自检信息 + 桌面通知开关。

### 4.3 全量可调参数清单（`settings.json`）

| 分组 | 参数名 | 默认值（v1 推荐） | 说明 |
| :--- | :--- | :--- | :--- |
| **运行与安全** | `mode` | `"DRY_RUN"` | `DRY_RUN` / `PAPER` / `LIVE`（默认安全观察） |
| | `paused` | `false` | 暂停自动开仓（**不暂停**已有持仓的止盈/强制平仓监控） |
| | `account_hash` | `""` | 留空自动取网关唯一账户；多账户时必须显式选择 |
| | `max_consecutive_losses` | `3` | 连续亏损达到 N 次后自动暂停自动开仓并发送桌面通知（0=关闭） |
| **信号与时间** | `require_wed_below_prev_fri` | `true` | 是否要求周三评估价 `< 上周五收盘价`（关闭则每周三都做） |
| | `eval_minutes_before_close` | `15` | 周三收盘前 N 分钟评估并开仓（常规 15:45 ET，半日市自动 12:45 ET） |
| | `skip_friday_holiday_spread` | `true` | 周五休市周（如 Good Friday）是否跳过 Bull Put Spread |
| **策略与选腿** | `strategy_type` | `"bull_put_spread"` | `"bull_put_spread"` 或 `"long_call"` |
| | `expiry_choice` | `"this_friday"` | Bull Put Spread 默认 `"this_friday"`；Long Call 默认 `"next_friday"` |
| | `strike_mode` | `"pct_offset"` | `"pct_offset"`（按现价百分比）或 `"delta"`（按期权链 Delta） |
| | `short_offset_pct` / `long_offset_pct` | `-1.0` / `-4.0` | Bull Put Spread 短/长腿偏移（Long Call 用 `call_offset_pct = 0.0`） |
| | `short_target_delta` / `long_target_delta` | `0.30` / `0.15` | `strike_mode == "delta"` 时生效（Long Call 用 `call_target_delta = 0.50`） |
| | `max_spread_width_usd` / `min_spread_width_usd` | `10.0` / `2.0` | 防止极端行情选出过窄或过宽价差 |
| **流动性过滤** | `max_bid_ask_pct` | `20.0` | 组合买卖价差占 Mid 比例上限（超过放弃开仓） |
| | `min_open_interest` | `100` | 单腿最小未平仓量 |
| | `min_credit_usd` | `0.20` | Bull Put Spread 最小净收权利金（美元/股） |
| | `min_return_on_risk_pct` | `10.0` | Bull Put Spread 最小 `净收权利金 / 最大风险` 门槛 |
| **仓位（1R）** | `risk_mode` | `"fixed_usd"` | `"fixed_usd"`（固定美元）或 `"pct_equity"`（账户净值比例） |
| | `risk_fixed_usd` / `risk_pct_equity` | `500.0` / `1.0` | 单笔最大风险预算 `1R` |
| | `max_contracts` | `10` | 单笔手数硬上限（兜底防算错） |
| **挂单与离场** | `chase_interval_sec` / `chase_step_usd` | `15` / `0.01` | 限价单追价节拍与步长 |
| | `entry_max_chase_usd` / `entry_timeout_sec` | `0.05` / `180` | 开仓最大让价与超时撤单时间 |
| | `profit_take_pct` | `85.0` | Bull Put Spread 收掉 85% 权利金即自动平仓（0=关闭） |
| | `profit_take_residual_usd` | `0.08` | 价差买回价 `≤ $0.08` 即自动平仓（与上面取“任一满足”） |
| | `stop_loss_r` | `0.0` | 可选止损线（占 1R 比例，如 `0.75`；`0.0` 表示关闭、靠价差本身封顶） |
| | `spread_exit_minutes_before_close` | `25` | Bull Put Spread 周五收盘前 N 分钟强平（常规 15:35 ET，半日市 12:35 ET） |
| | `call_exit_minutes_before_close` | `15` | Long Call 周四收盘前 N 分钟强平（常规 15:45 ET，半日市 12:45 ET） |
| | `exit_max_chase_usd` | `0.15` | 强平阶段允许更宽让价；收盘前 5 分钟兜底挂对手盘自然价限价单 |
| | `monitor_interval_sec` | `30` | 持仓期间盘中盯市刷新间隔 |

---

## 5. 交由实现者决定的细节（Left to the Builder）
- GTK4 具体 CSS 样式、Cairo 曲线图配色细节与桌面通知（`Gio.Notification` / `notify-send`）实现方式。
- `calendar.py` 选用内置精确美股 NYSE 假日/半日市规则表或轻量库，只要单元测试覆盖 2021–2035 全部感恩节、黑五、耶稣受难日、独立日/圣诞节半日市即可。
- 安装脚本 `./scripts/install.sh`（建立 `.venv`、editable 安装 `schwab-client`、生成 `.desktop` / CLI wrapper / `systemd --user` unit）与完整单测/Mock 网关集成测试套件。
- 已有历史数据 `~/market-data/bars/USO_daily1_*.csv` 的自动发现逻辑，供 UI 回测按钮直接读取。
