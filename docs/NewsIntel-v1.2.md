# NewsIntel v1.2（相对 v1.1.1 的行为 delta）

**权威宿主：`Gate-v1.0.8.md`。本文只列与 v1.1.1 冲突或新增的行为；冲突以宿主为准。**

## 相对 v1.1.1 的变更

1. **COOLDOWN**：A 级**撤系统开仓单**；B 级默认不撤（`cooldown_b_cancel=false`）；仍不 reduce / tighten / slippage。
2. **约束合并引擎**：多窗并存时布尔取 OR、杠杆取 min、`position_action` 取更严；`phase` 仅展示。
3. **RiskGuard 双路径**：News 只作用于开仓；平仓/止损/保护单不查 News。
4. **订单三态**：`SYSTEM_ENTRY` 撤 / `SYSTEM_PROTECT` 留 / `FOREIGN` 按 policy / `UNKNOWN` 不撤+本地接管+P0。
5. **reduce**：目标持仓量幂等（`ni_reduce_progress`）；**tighten**：≤3s 无保护窗。
6. **启动**：lease 先于 Ready；过期窗归档；时钟 5–30s 用单调推算。
7. **`/feed/manual`**：`X-NewsIntel-Local-Token` + 同源 + 10/min。
8. **关键词**：confidence &lt; medium 不进 COOLDOWN；同词 24h ≥3 → 复核队列。
9. **CSV**：强制 `timezone`（IANA），缺失整批拒绝；入库转 UTC。
10. **回测**：`news_window_filter=off|exclude|only` 三模式对比。
11. **`enforce_risk=false`**：全部防守动作关闭，UI `ALERT ONLY`。
12. **默认**：`reduce_ratio=0.3`。

细节与测试矩阵见 `Gate-v1.0.8.md` §5 / §10。
