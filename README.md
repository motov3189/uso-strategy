# USO Strategy · 纯规则周度期权自动交易系统

独立的 USO 规则化周度期权自动交易系统，由 **独立后台守护进程（`systemd --user`）** 与 **原生 GTK4 桌面 UI** 组成，行情与委托全部经本机 `schwab-gateway`（`127.0.0.1:8791`）完成，本程序不存储任何 Schwab 凭据。

## 核心规则（v1 默认）

- **信号过滤**：周三收盘前 15 分钟（常规 `15:45 ET`，半日市自动提前至 `12:45 ET`）判定 `USO 实时价 < 上周五收盘价`。
- **默认策略**：`Bull Put Spread`（当周周五到期，**Delta 模式 `0.35Δ / 0.15Δ`**，宽度钳位 `[2, 10]` 美元；可切换百分比偏移或 `Long Call` 下周周五 ATM）。
- **1R 仓位**：按单笔最大风险预算 `1R` 向下取整算手数（预算不足 1 手直接跳过，绝不向上取整）。
- **离场与防 Pin Risk**：支持提前止盈（默认收掉 `85%` 权利金或残值 `≤ $0.08`）、可选止损与周五 `15:35 ET`（半日市 `12:35 ET`）兜底强平；保护长腿 `Bid = $0.00` 或收盘前 10 分钟组合单未成时自动退化为单腿 `BUY_TO_CLOSE` 买平空头 Put。

## 安装与启动

```bash
./scripts/install.sh
```

- 后台服务：`systemctl --user status uso-strategy-daemon.service`（默认监听 `127.0.0.1:8795`）
- 桌面 UI：`uso-strategy` 或 `./run.sh`（也在应用菜单中注册了 `USO Strategy`）
- 运行单测：`.venv/bin/pytest -v`

## 配置与数据位置

- `~/.config/uso-strategy/settings.json`：全量可调策略参数（可在 UI 实时修改热生效）
- `~/.config/uso-strategy/daemon.json`：本机后台端口与随机 Bearer 令牌
- `~/.local/share/uso-strategy/uso_strategy.sqlite3`：周度幂等状态机、委托审计、行情快照与事件日志
