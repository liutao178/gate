# BTC EMA 离线研究和影子观察

以下命令在 `backend` 目录执行。无需 API Key。不要在主服务进程中运行这些脚本。

## 影子观察

`./.venv/Scripts/python -m scripts.shadow_ema` 只读取 Gate TESTNET 的 BTC_USDT 公开合约 K 线，不读取账户密钥，不提交委托。`--once` 只更新一次。常驻模式每分钟收盘后约 5 秒更新，未设置开机自启。保留本地 18746 端口作为单实例锁，不提供网络服务。

`data/shadow_ema/state.json` 中 `cursor` 为下一根待处理分钟线的 Unix 秒时间，`observed_minutes` 是已处理分钟数，`signals` 是累计信号，`equity` 包含浮盈亏。`accounts` 下的 `position` 和 `trades` 分别是虚拟持仓和已结束的交易。两个账户均以 2,000 USDT 起步，`original` 是 EMA 20/50 对照，`filtered` 是 EMA 30/80 加环境与多周期过滤。两者均不是实际账户成交，未包含 AI、资金费、真实排队及全部风控。每分钟使用相同采样决定，信号最早在下一分钟虚拟成交。

停止：`New-Item -ItemType File -Path data/shadow_ema/stop`，等待当前轮结束。恢复：确认旧进程已退出，移除该标记后重新执行启动命令。重启沿用原账本，已处理的分钟不会重复成交。启动前有缺口时尝试公开行情回补；历史不足时停止推进，检查 `stderr.log`，不要手改时间游标。长时间中断要先归档旧账本再开始新一期。

## 策略实验室

在本机 Vite 开发或预览服务打开 `http://127.0.0.1:5173/lab`（Gate → 策略实验室）。`GET /lab-snapshot` 只读本地影子账本，静态构建文件本身不提供此接口。页面随 Gate 快照更新自动读取，每 15 秒最多一次，隐藏时暂停，也可以手动刷新。

曲线按北京时间显示最近 1、6 或 24 小时，最多保留 1,441 个分钟点，不补造旧账本历史。信号与过滤保留两组最近共 240 条判断，待撮合结果在下一分钟更新。超过 150 秒未推进会显示延迟；先手动刷新，再检查 `data/shadow_ema/state.json` 的 `cursor`、影子进程及启动时指定的错误日志（当前为 `data/shadow_ema/lab-err.log`）。

## 历史验证

`./.venv/Scripts/python -m scripts.long_ema` 读取或下载 Gate 正式市场公开历史分钟线。报告 `data/gate_public/long-ema.json` 以结束年份为键，每段为上一年 12 月到当年 11 月 UTC，独立起算。`monthly_net` 按平仓月份记净额（USDT），无平仓的月份不列出。`underwater_days` 按已平仓权益高点间隔计算，含截至期末尚未恢复的时段。`without_top5_pct` 是直接剔除五笔最大盈利的敏感度指标，不是重算仓位后的收益。

每年度使用 46–50 共五个采样种子；`original` 为原参数，`candidate` 为 30/80 不加过滤，`filtered` 为加过滤，`stress` 为过滤版手续费和滑点乘 1.5，`touch` 为穿价成交版本。排除有缺口的小时并在断档前结算。与影子账本共用简化撮合：整数合约、25% 仓位上限、15 分钟冷却、15% 回撤暂停开仓、双边手续费、退出滑点和同分钟止损优先。不含资金费，也不等同于完整 RiskGuard 历史复核。实时报价和历史数据来源不同，不能直接拼接收益。
