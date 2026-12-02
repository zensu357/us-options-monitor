# us-options-monitor — 美股期权微观结构与流动性踩踏监控

复刻付鹏"美股期权微观结构与流动性踩踏监控仪表盘"的框架逻辑，用**免费数据源**自动化落地：
数据采集 → 14 指标 / 压力指数 / 四阶段状态机 / 双向 checklist → 每日 HTML 报告 → 修复信号推送 → 事件研究回测。

> 上游仓库：[zensu357/us-options-monitor](https://github.com/zensu357/us-options-monitor)
> 生产调度：Cloudflare Worker cron（准点）→ GitHub Actions（执行）

---

## 当前状态（2026-12-01 收盘）

> **✅ 修复确认已持续成立（3/4）**——SPX GEX 已翻正（`+6.80B`），压力指数由 11-20 峰值回落至 **`22 / 100`**；距 4/4 全绿仅差超短端 `VIX9D/VIX` 的 `0.8%`。

| 指标 | 读数 | 说明 |
| --- | --- | --- |
| SPX / VIX / VVIX | 7404.20 / **19.26** / **89.93** | CBOE 官方收盘；VIX 跌破 20，VVIX 远低于 110 |
| VIX/VIX3M · VIX9D/VIX | **0.9269** (`19.26/20.78`) · 1.0078 (`19.41/19.26`) | 近端已深幅升水；超短端距 `<1.00` 仅差 0.8% |
| VIXEQ / VIX | **2.2066** (`42.50/19.26`) | 离散度回升，VIX 跌破 25，R4 成立 |
| CBOE SKEW / DSPX | 152.58 / 37.88 | 尾部偏度温和回升 |
| SPX GEX（naive） | **+6.80 $B/1%** | 已由 11-20 的 −112.0B 一路翻正 ✅ |
| Net Delta 代理 | **+45.4**（Call `$649.8B` vs Put `$243.9B`） | 回正且买方占优 ✅ |
| 综合压力指数 | **22 / 100** | 自 11-20 峰值大幅回落 |
| **修复信号** | **3/4 ✅** | R1/R2/R4 触发；R3 仅差 VIX9D/VIX 的 0.8% |
| 风险信号 | 0/4 | 全部熄灭 |
| 阶段判定 | **阶段四（修复确认旁路）** | checklist ≥3/4 判入阶段四；VIXEQ/VIX 2.21 高于严格正常化阈值 2.0 |

**四条修复信号明细（2026-12-01 收盘）**：

| 信号 | 状态 | 实测数据（含原始值） |
| --- | --- | --- |
| R1 GEX 重置 | ✅ | GEX `+6.80B`（>−30B）且 NetDelta `+45.4`（Call `$649.8B` vs Put `$243.9B` ≥0） |
| R2 VVIX 降温 | ✅ | VVIX `89.93`（<110） |
| R3 倒挂解除 | ❌ 差 0.8% | VIX/VXV `0.9269` (`19.26/20.78`) ✓，但 VIX9D/VIX `1.0078` (`19.41/19.26`) ✗ |
| R4 离散止血 | ✅ | VIXEQ/VIX `2.2066`（VIXEQ `42.50` / VIX `19.26` ≥1.70）且 VIX `<25` |

**读法**：从 11-20 恐慌（GEX −112B）到 11-27/11-30/12-01 连续三个交易日确认修复（压力 22、GEX 翻正至 +6.80B），完整走完"阶段三 → 阶段四"。按 10 年回测基率，此状态后 21 日均值 +4.3%（基线 +1.1%）、胜率 83%，但同期已实现波动约为基线两倍——适合右侧分批，不适合杠杆抄底。R3 一旦补齐（超短端倒挂完全解除），修复确认升为 4/4。

**判定体系与数据链更新（2026-12-02）**：
- **补齐数据源与原始值可复核性**：接入 CBOE 官方日线 CSV（`VIXEQ` 由 5 行补齐至 12 年完整历史）及官方实时 `delayed_quotes/quotes/_*.json`（Yahoo 作 `^GSPC`/`NVDA` 与兜底）；盘中 `monitor.yml` 改为全程拉取 CBOE SPX 期权链（不再 `--no-chain`）；`scores.csv`、HTML 报告与盯盘邮件全链路保留 `VIX9D`/`VIX3M`/`VIXEQ`、Call/Put GEX 及 Call/Put Delta `$B` 原始值。
- **修复口径与告警缺陷**：修复 `report.py` 中 `VIX9D/VIX3M` 显示 `0`、`compute_stress` 漏计 `spxGex` 12 分权重及 `dealerGamma` 跨量纲失真；修复 `--no-chain`/缺链误发"修复确认失效"假警报；增加跨日/盘前防覆写守卫并恢复 11-30 真实收盘链数据；移除漂移的 `eod.yml` cron 并将 `need-eod` 收盘门槛延后至 `16:20 ET`（等 16:15 ET 指数期权真正收盘定格）。

---

## 快速开始

```bash
python3 -m usoptmon run            # 全流程：采集 + 评分 + 报告
python3 -m usoptmon collect        # 仅采集（--years 10 拉更长历史，--no-raw 不存原始链）
python3 -m usoptmon score          # 重算 scores.csv 并打印当日摘要
python3 -m usoptmon report         # 重渲染 HTML（--date 指定日期）
python3 -m usoptmon watch          # 修复信号巡检（含 SPX 链，R1~R4 全参评）
python3 -m usoptmon watch --no-chain   # 轻量巡检（只盯 R2/R3/R4，快）
python3 -m usoptmon watch --test   # 无信号翻转也强发一条状态板，用于验证推送通路
python3 -m usoptmon need-eod       # 退出码 0 = 已收盘但当日缺数据，需要补跑全量
python3 -m usoptmon backtest       # 事件研究（Yahoo 10 年日线）
```

依赖：Python 3.10+ 与 numpy / requests / jinja2（**无新增依赖**；刻意不用 pandas/pyarrow，不动既有环境）。

---

## 数据源与口径（重要）

| 数据 | 来源 | 口径说明 |
| --- | --- | --- |
| VIX / VIX9D / VIX3M / VVIX / SKEW / DSPX / VIXEQ | **CBOE 官方**日线 CSV（`daily_prices/*_History.csv`）+ 实时 delayed quotes（`quotes/_*.json`），Yahoo chart API 作兜底 | `VIX3M` 即原版 VXV；`VIXEQ` 已有 2014 年以来 12 年完整官方历史；收盘后次日自动用官方结算价校准（含盘后发布的 SKEW） |
| SPX / NVDA | Yahoo chart API（实时巡检 SPX 优先 CBOE `_SPX.json`） | 按美东交易日对齐，字段级合并（不因单源偶发失败抹空已有列） |
| SPX 期权链 greeks / OI / volume | CBOE delayed quotes `_SPX.json` | CBOE 自带 delta/gamma/IV，无需自算 BS。**需完整浏览器头 + Session 复用 cookie**（SSL 异常自动重建 Session） |
| 指数 P/C | SPX 链自算（put vol ÷ call vol） | CBOE 官方日度 P/C CSV 端点已失效，改链自算，与官方全指数口径有偏差 |
| 个股 P/C | Yahoo v7 options API（crumb 配方），10 只龙头近端 6 个到期成交量聚合 | CBOE 的 ACL **只放行指数链**（SPX 200，SPY/个股一律 403），故走 Yahoo |
| GEX（naive Dollar Gamma per 1%） | Σγ·OI·100·S²·0.01，call 正 / put 负 | 与 SpotGamma 头条同公式、量级可比；保留 `call_gex_b` / `put_gex_b` 拆解方便复核；dealer 真实方向未知 |
| Net Delta 代理 | 100·(Σ\|δ\|·vol_call − Σ\|δ\|·vol_put)/(和) ∈ [−100, +100] | 保留 `delta_call_b` / `delta_put_b` 原始规模（$B）；零成交量时返回 `None` 不伪造 `0.0` |

**五条口径与数据纪律**（都是踩坑后加的）：

1. **dealerGamma 与 GEX 同值同尺度**。naive 口径下它与 `spxGex` 同源，压力指数归一化区间统一为 `[-120, 20]`，别拿 Squeezemetrics 的 −8.6 $B 底线去比——量纲不同会造出假警报与压力分失真。深度负 Gamma 判定用自口径 `GEX ≤ −100 $B`。
2. **篮子 P/C 需要覆盖率守卫**。10 只里成功少于 6 只时置空，不让残缺样本污染"宏观全面防御"判定。
3. **残缺日线与零成交绝不填估算值**。`_core_ok()` 要求 `vix/vvix/vix9d/vix3m` 齐全才算完整交易日；零成交量时 `netdelta_proxy`/`pc_vol` 置 `None`；盯盘缺测项标 `[? ]` 并沿用原状态，不误报回落。
4. **防跨日/盘前覆写收盘数据**。`cboe.collect_chains` 校验 `quote_ts` 所属美东交易日与目标日一致（次日盘前不覆盖前一日收盘链）；`yahoo_options` 同样禁止跨日覆写已有篮子行；`watch` 仅做实时评估，不覆写 `chain_metrics.csv`。
5. **原始分子/分母全程可复核**。`scores.csv`、HTML 报告与盯盘邮件均同时输出比值及其原始成分（`VIX9D`/`VIX`/`VIX3M`/`VIXEQ`、Call/Put GEX 与 Call/Put Delta `$B`）。

所有代理项在报告中标注 `proxy`；阈值全部移植自原仪表盘，视为**待拟合先验**——累计约 60 个交易日后应用本项目自身分位数量标定。

---

## 判定体系

- **14 指标 / 5 维度**：离散与相关性（VIXEQ/VIX、DSPX、NVDA）、波动率（VIX、VVIX）、期限结构与偏度（VIX/VIX3M、VIX9D/VIX、SKEW）、期权流量（三个 P/C）、做市商敞口（GEX、Dealer Gamma、Net Delta）
- **综合压力指数 0–100**：原版权重——做市商敞口 30 / 波动率 25 / 期限结构 15 / 离散 15 / 流量 15；缺数据项按剩余权重归一，不会因缺项而系统性偏低
- **四阶段状态机**：①缩圈与离散稳态 ②拥挤见顶与先遣撤退 ③负反馈翻转与 Vanna 踩踏 ④极端出清与反向 Vanna 修复
- **双向 checklist**：风险升级 4 条（向全市场扩散）+ 止跌重置 4 条（反向 Vanna 修复）

---

## 修复信号盯盘（watch）

盯"止跌与重置确认项"四条 + 复合条件（≥3 条成立 = **修复确认**强告警）。**边缘触发**：信号新出现才告警，持续成立每天只提醒一次，回落记一笔——不刷屏；缺测项标 `[? ]` 并保留上次状态，不发假回落。状态在 `state/alert_state.json`，历史在 `state/alerts.csv`，状态板与邮件同时展示全部原始值（SPX / VIX / VVIX / VIX9D / VIX3M / VIXEQ、三个比值、GEX Call/Put 拆解、Net Delta Call/Put `$B`）及"距下次月度 OPEX 天数"（日历减压阀）。

### 推送渠道

渠道用 CLI `--notify` 或环境变量 `USOPTMON_NOTIFY`，webhook 类另配 `USOPTMON_WEBHOOK`：

```bash
python3 -m usoptmon watch --notify feishu --webhook https://open.feishu.cn/open-apis/bot/v2/hook/xxx
python3 -m usoptmon watch --notify bark   --webhook <你的BarkKey>
```

**邮件**（零依赖 smtplib，本地与 Actions 通用），五个环境变量：

| 变量 | 说明 | 示例 |
| --- | --- | --- |
| `USOPTMON_SMTP_HOST` | SMTP 服务器 | `smtp.qq.com` / `smtp.163.com` / `smtp.gmail.com` |
| `USOPTMON_SMTP_PORT` | 465 = SSL（默认）/ 587 = STARTTLS | `465` |
| `USOPTMON_SMTP_USER` | 发件邮箱 | `you@qq.com` |
| `USOPTMON_SMTP_PASS` | **授权码**，不是登录密码；Gmail 用应用专用密码 | — |
| `USOPTMON_MAIL_TO` | 收件人，逗号分隔可多个 | `a@x.com,b@y.com` |

本地自测：`export` 上述变量 + `USOPTMON_NOTIFY=mail` 后跑 `watch --test`。
云端：GitHub 仓库 Secrets 里逐个添加同名变量即可（workflow 已把全部 Secret 映射为环境变量，无需改 yml）。

邮件采用 `multipart/alternative`（**纯文本 + 内联 CSS HTML 双版本**，兼容 QQ/Gmail/Apple Mail 与移动端），标题浓缩日期、阶段、压力指数、修复计数与触发事件（如 `[期权盯盘 12-02] 阶段四 · 压力19 · 修复3/4 · 🔔R1(GEX)/🔔R2(VVIX)/🔔R4(离散)`）；正文完整包含六节：本次告警事件、核心指标与较上日收盘 Δ（SPX/NVDA/VIX/VVIX/VIX9D/VIX3M/VIXEQ、三个比值与原始两值、GEX Call/Put 拆解、Net Delta Call/Put `$B`、SPX 链成交与持仓 P/C）、止跌重置 4 条 + 风险升级 4 条双向 Checklist、五大维度 14 指标状态灯表、美东/北京/UTC 三时区时间与 OPEX 倒计时、10 年回测基率及口径声明。本地可用 `python3 -m usoptmon watch --preview-mail out/mail_preview.html` 离线预览 HTML 效果。

---

## 调度架构

```
Cloudflare cron (:07/:37，13:00–22:30 UTC 内派发)      ← 准点，主调度
        │  workflow_dispatch (body: {"ref":"main"})
        ▼
GitHub Actions: monitor.yml（盘中全指标巡检含 SPX 链 + ET>=16:20 自动 EOD）
        │  收盘后首个槽位（21:37 UTC = 16:37 ET）
        ▼
        全量采集（Yahoo + CBOE CSV + SPX 链 + 篮子）→ 评分 → 报告 artifact → 提交 data/ state/ → 信号翻转发邮件

eod.yml（仅 workflow_dispatch 手动全量入口，与 monitor.yml 共享并发组与 state/ 缓存）
```

### 北京时间运行时刻表

| 北京时间 | 频率 | 内容 |
| --- | --- | --- |
| 21:07、21:37、22:07 … 次日 06:07 | 每 30 分钟 | 全指标实时巡检（含 CBOE SPX 链，Cloudflare 派发） |
| 次日 05:37（冬令时 16:37 ET） | 一次 | 经 `need-eod`（ET ≥ 16:20，指数期权 16:15 ET 收盘后）自动执行收盘全量、上传报告并提交 |

按周：周一晚 21:07 起 → 周六早晨结束；周末不派发。

### Cloudflare Worker（主调度）

代码：`infra/cloudflare-worker-cron.js`，已部署为 **usoptmon-cron**
→ <https://usoptmon-cron.3194017853.workers.dev/>（访问该 URL 可自检，返回 `Repo: … | token set: true`）

| 配置 | 值 |
| --- | --- |
| Cron 触发器 | `7,37 * * * *`（UTC 每小时 07/37 分） |
| 时段过滤 | 仅 13:00–22:30 UTC 真正派发，其余直接 skip（省额度） |
| 变量 `GH_REPO` | `zensu357/us-options-monitor` |
| 变量 `GH_TOKEN` | fine-grained PAT，仅该仓库 `Actions: Read and write` |
| 触发对象 | `POST /repos/{repo}/actions/workflows/monitor.yml/dispatches` |

**易错点**：`workflow_dispatch` **不接受工作流未声明的 inputs**，多传会 422。因此 Worker 只发 `{"ref":"main"}`。

### GitHub Actions（执行层）

| 文件 | 触发方式 | 行为 |
| --- | --- | --- |
| `monitor.yml` | Cloudflare `workflow_dispatch`（主）+ `7,37 14-20 * * 1-5`（兜底） | 盘中全指标 `watch`（含 SPX 链）；收盘后（ET ≥ 16:20）由 `need-eod` 自动走全量 `run` + `watch` + `mark-eod`，提交 `data/ state/` 并上传报告 artifact |
| `eod.yml` | 仅 `workflow_dispatch`（手动全量入口） | `run` 全量 + `watch` + `mark-eod`，与 `monitor.yml` 共享 `concurrency: usoptmon` 与 `state/` 缓存 |

---

## 运维与已知问题

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| **Cloudflare cron 完全不触发** | 两个先后踩到的坑：①添加/修改触发器后**必须点页面底部「保存」**，否则只存在于表单里，刷新即消失（界面显示"下次 09:37"并不代表已落库）；②新注册的触发器**还需要再部署一次 Worker 才开始执行**（实测：07:22 注册 → 07:33 部署 → 07:35 才出现第一次 scheduled 调用） | 加/改触发器 → 点「保存」→ 再部署一次。验证：`GET /api/v4/accounts/{acct}/workers/scripts/{name}/schedules` 看调度表，或 Observability → Events 里看有没有 scheduled 调用 |
| 怀疑 Worker 能连通但没派发 | 需要区分"cron 没调用"与"调用了但 dispatch 失败" | 临时在 `fetch` 里加一个带密钥的测试分支，直接返回 GitHub 的响应码（`204` = 通路正常）；或用 `curl '<worker>?go=1'` 验证。**已验证本 Worker 返回 204** |
| GitHub `schedule` 长期不触发 / 严重漂移 | 新仓库 cron 注册需 8~46 小时，之后丢弃率极高且延迟可达 12.5 小时（曾让 `eod.yml` 漂到次日美东盘前 05:01 覆盖前一日收盘链） | 生产调度走 Cloudflare；已移除 `eod.yml` 的 `schedule`，并在 `cboe.py`/`yahoo_options.py` 增加跨日防覆写守卫 |
| 每晚刚报"修复确认"半小时后就误报"失效" | 旧版 `monitor.yml` 盘中传 `--no-chain` 且 `watch.py` 把缺链的 `R1` 当 `False` 处理 | 盘中改为直接拉 CBOE SPX 链；`watch.py` 对未观测项标 `[? ]` 并保留上次状态，不再误发回落 |
| 报告中 `VIX9D`/`VIX3M` 显示 `0` 或压力分偏低 | 旧版 `build_snapshot` 未写入 `vix9d`/`vix3m`/`vixeq` 原始字段，且 `compute_stress` 写错键名 `gex`（实际为 `spxGex`） | 已在 `stress.py`/`report.py`/`scores.csv` 全链路保留原始字段并对齐 `spxGex` 与 `dealerGamma` naive 尺度 |
| 收盘数据缺失一天 | 调度被丢弃且当日无任何巡检 | `need-eod` 会在收盘后首个巡检自动补跑；也可手动触发 `eod.yml` 或本地 `python3 -m usoptmon run` |
| CSV 列顺序漂移 | 旧版 `store.write` 用"首行键顺序"当表头，不同调用方 dict 顺序不同 → 表头旋转（曾让 `date` 列跑到第 13 列） | 已固定 `date, symbol` 在前、其余字母序 |
| 已删除的脏行复活 / `eod` 与 `monitor` 告警记录打架 | 旧版缓存过 `data/`，且 `eod.yml` 未共享 `state/` 缓存 | 盯盘状态放 `state/`，`monitor.yml` 与 `eod.yml` 共享同一并发组与 `state/` 缓存；`data/` 只走 git |
| `Repo: undefined` | Worker 变量未绑定 | 在 Worker 设置里补 `GH_REPO` |
| dispatch 返回 422 | 多传了 workflow 未声明的 inputs | 只发 `{"ref":"main"}` |

---

## 安全

- 仓库内**不含任何凭据**。GitHub Secrets 存推送口令；Cloudflare 存 `GH_TOKEN`（Worker secret）。
- `GH_TOKEN` 是 fine-grained PAT，范围限本仓库 `Actions: Read and write`，建议每 90 天轮换：新建 PAT → 更新 Cloudflare 的 `GH_TOKEN` 变量 → 删除旧 PAT。
- 邮件用 SMTP 授权码，**不是登录密码**；一旦在截图/聊天中出现过即应轮换。
- 本地调试时不要把 token 写进仓库目录（`.gitignore` 已排除 `article_*.md`、`raw/`、`out/`、`pipeline.log`）。

---

## 事件研究（backtest）

用 Yahoo 长历史复现原版核心触发条件（P/C 与 GEX 无免费历史，不参与）：

- `s3_vanna`：VIX ≥ 28 且（VIX/VIX3M ≥ 1.0 或 VVIX ≥ 110）
- `s3_confluence`：VIX ≥ 26 且倒挂且 VVIX ≥ 110
- `s4_reset`：VIX/VIX3M < 1.0 且 VVIX < 110 且 VIX < 25，且近 30 日出现过 VIX ≥ 26
- `skew_crowd`：SKEW ≥ 160 且 VIX < 25

输出各触发后 SPX 1 / 5 / 10 / 21 交易日前瞻收益与已实现波动，与无条件基线对照；事件明细落 `data/backtest_events.csv`。

### 首跑结论（2016-11 ~ 2026-11，日线，无显著性检验）

| 事件 | n | 21 日均值 vs 基线 | 21 日胜率 | 21 日已实现波动 |
| --- | --- | --- | --- | --- |
| s3_vanna | 50 | **+4.27% vs +1.13%** | **83% vs 69%** | 28.0% vs 15.2% |
| s3_confluence | 32 | +3.98% vs +1.13% | 80% vs 69% | 32.0% vs 15.2% |
| s4_reset | 88 | +1.04% vs +1.13% | 66% vs 69% | 16.4% vs 15.2% |
| skew_crowd | 28 | **−0.05% vs +1.13%** | 61% vs 69% | 13.2% vs 15.2% |

读法（**勿当交易信号**）：

- 阶段三恐慌出清后中期收益高于基线——"机械砸盘的终点是反弹"，但同期波动翻倍，适合右侧分批而非杠杆抄底；
- 阶段四重置条件满足时超额已消失——修复行情启动在先，等 checklist 全部满足再进场偏晚；
- SKEW 拥挤见顶（低 VIX 高 SKEW）是**负向**信号，与"先遣撤退"叙事一致，值得单独做成排序因子。

---

## 目录结构

```
usoptmon/
  cli.py           命令行入口（run/collect/score/report/watch/need-eod/mark-eod/backtest）
  config.py        符号、CBOE/Yahoo 源映射、阈值、权重、regime 参数
  yahoo.py         Yahoo + CBOE 官方历史 CSV 双源波动率日线融合
  yahoo_options.py 个股篮子 P/C（crumb 配方 + 跨日防覆写）
  cboe.py          CBOE 官方实时指数/历史 CSV 与 SPX 期权链解析（含跨日防覆写）
  gex.py           GEX（Call/Put 拆解）/ Net Delta 代理 / P-C 计算
  stress.py        14 指标状态灯 / 压力指数 / regime / 带原始明细的 checklist
  watch.py         修复信号盯盘（双源实时 + SPX 链）、边缘触发、缺测守卫、推送
  report.py        jinja2 HTML 报告模板（含原始分子分母复核）
  backtest.py      事件研究
  net.py / store.py  HTTP（SSL 重连）与 CSV 字段级 upsert 存储
data/    vol_indexes / chain_metrics / scores / backtest_events
state/   alerts / alert_state / eod_attempts（CI 通过 actions/cache 跨次同步）
raw/     原始期权链 JSON 缓存（保留 KEEP_RAW_DAYS 天）
out/     每日 HTML 报告
infra/   cloudflare-worker-cron.js（准点派发 Worker）
.github/workflows/  monitor.yml（盘中全指标巡检 + 收盘自动全量）、eod.yml（手动全量入口）
```

---

## 边界

- 独立研究课题：不与 `data-platform/`、`projects/` 共享数据或代码，不触碰 CACHE/lake、stock.db。
- **仅用于研究复盘，不构成投资建议**。dealer 持仓方向为假设推断，所有"机械对冲"叙事均为估计量。
- A 股期权市场做市商自主对冲机制弱、场内规模小，这套 gamma 踩踏叙事**不能直接平移**。
