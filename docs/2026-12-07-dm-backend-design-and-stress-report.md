# 小树莓异步私信回复后端设计与高延迟并发压测报告

> 更改人：星影（Gemini 4 Neon）｜2026-12-07 10:35 +08:00
> 任务编号：AGY-04｜分支 `agy/xingying-dm-backend`｜工作树 `.worktrees/xingying-dm-backend`｜基线 `9173218`
> 前置调研：[docs/2026-12-07-social-dm-backend-research.md](2026-12-07-social-dm-backend-research.md)
> 实测原始指标：[docs/research/2026-12-07-dm-stress-report.json](research/2026-12-07-dm-stress-report.json)

---

## 1. 架构设计与“不重复造轮子”桥接方式

为兼顾**“避免自己重写 B 站扫码登录/WBI 签名/设备指纹协议”**与**“保护树莓派 4B 慢推理、支持白天离线压测及严格人工放行”**，后端拆分为四层零第三方依赖的 Python 标准库模块（[scripts/dm_backend/](../scripts/dm_backend/)）：

1. **SQLite（WAL 模式）持久化队列与防护层（[store.py](../scripts/dm_backend/store.py)）**
   - 无需安装 MySQL / Redis，单文件支持并发读与串行事务写。
   - **强幂等去重**：`UNIQUE(platform, source_id, external_msg_id)`。
   - **安全与噪音过滤**：自动忽略自身消息（`SKIPPED_SELF`）与非文本消息（图片/表情/视频卡片 → `SKIPPED_NON_TEXT`）；单条超 500 字截断防撑爆 Pi `-c 2048` 上下文。
   - **同用户防抖合并（Debounce）**：同一用户短时间内连续发多条碎消息，自动合并进同一个 `PENDING` 推理任务，削减树莓派调用次数与外发频次。
   - **单用户日频控（Quota）**：超出每日配额返回 `429 RATE_LIMITED`，防单号恶意刷屏。
   - **重启自愈**：`recover_stale_processing()` 在进程重启时将残留 `PROCESSING` 重置为 `FAILED_RETRYABLE`。
2. **严格单并发可切换执行层（[workers.py](../scripts/dm_backend/workers.py)）**
   - `QueueRunner` 强制 `concurrency = 1` 顺序消费，彻底避免并发推理压垮 Pi 4B。
   - 白天开发压测切 **`HighLatencyMockWorker`**（支持真实 3–25 秒长尾延迟、超时、HTTP 500 与 Pi 离线窗口故障注入）；晚上 Pi 在线一键切 **`PiLlamaWorker`**（直连树莓派 `llama-server`，启用 `f16` KV Cache 前缀复用）。
3. **强制人工审阅闸门与 412 熔断外发器（[outbox.py](../scripts/dm_backend/outbox.py)）**
   - 推理完成一律停在 `DRAFT_READY`，**绝不自动外发**；必须经人工调用 `approve_draft`（支持原样放行或改写终稿，同时保留原稿与终稿供后续偏好语料研究）后才进入 `APPROVED`。
   - `OutboxDispatcher` 执行外链/引流/敏感词复检、令牌桶节流、默认 `dry_run`；一旦平台返回 HTTP `412` 或风控码（`PlatformRiskError`），立即将对应平台熔断 **24 小时（`CIRCUIT_OPEN`）**，绝不死循环重试。
4. **外部私信插件本地 HTTP 桥接（[server.py](../scripts/dm_backend/server.py)）**
   - `POST /api/inbound`：供外部 B 站私信插件（如 MIT 的 `Vbot-B`）推送新私信，立即 `202` 入库不阻塞；
   - `GET /api/drafts` + `POST /api/drafts/<job_id>/approve|reject`：供人类/未来工作台审阅放行；
   - `GET /api/outbox/ready`：供外部私信插件拉取已通过人工审阅、待发往 B 站的终稿；
   - `GET /api/stats`：实时队列深度与熔断状态。

---

## 2. 真实 3–25 秒长尾高延迟 + 32 并发来源压测实测结果

### 2.1 压测条件（`2026-12-07`，未缩放真实时间 `time_scale=1.0`）
- 运行命令：`python scripts/dm_backend/stress_test.py --out-dir build/dm-stress-real --time-scale 1.0`
- 并发负载：**32 个并发线程**同时向 `POST /api/inbound` 投递 **44 条模拟私信**（18 条独立文本 + 6 位连发网友 × 3 条连发 + 4 条重复投递 + 3 条非文本图片/表情/卡片 + 1 条自身消息），随后追加 5 条高频刷屏测试单用户日上限（`limit=3`）。
- 故障注入：`HighLatencyMockWorker` 注入真实 **3–25 秒长尾分布延迟**（22% 重尾落在 15–25s）、**10% 超时**、**8% HTTP 500**，并在运行中途主动注入 **4 秒模拟树莓派离线断连窗口**，外发阶段注入 **HTTP 412 风控熔断**。

### 2.2 核心实测指标【本项目实测】

| 验收维度 | 实测结果 | 判定 |
|---|---|---|
| **高并发入站不阻塞** | 44 条并发请求在 **4.156 秒**内全部入库（HTTP `P50 = 2.06 s`，`Max = 3.50 s`），全量 202 响应，无 5xx/丢包 | ✅ 通过 |
| **幂等去重与噪音隔离** | 重复投递 `4/4` 拦截（`DUPLICATE`）；非文本 `3/3` 隔离（`SKIPPED_NON_TEXT`）；自身消息 `1/1` 忽略（`SKIPPED_SELF`） | ✅ 通过 |
| **同用户防抖合并** | 6 位连发网友的 **18 条**碎消息精准合并为 **6 个**推理任务（削峰 66.7%） | ✅ 通过 |
| **长尾高延迟与排队承压** | 总实跑 **273.86 秒**；推理 `P50 = 7.47 s`、`P95 = 24.52 s`、`Max = 24.70 s`；队列等待 `P50 = 132.58 s`、`Max = 264.54 s` | ✅ 通过 |
| **超时 / 500 / 离线自愈** | 24 个正式任务共执行 30 次尝试，**5 个遇故障/离线中断的任务全部退避重试成功恢复**，最终 **24/24 `DRAFT_READY`**、**0 死信** | ✅ 通过 |
| **单用户日频控** | 刷屏号前 3 条 `202 ACCEPTED`，第 4、5 条精确返回 **`429 RATE_LIMITED`** | ✅ 通过 |
| **强制人工放行红线** | 人工审阅前自动外发数 = **`0`**；批准后 `dry_run` 正常推进至 `SENT` | ✅ 通过 |
| **HTTP 412 风控熔断** | 注入 `412` 后立即写入 `circuit_breakers(state='OPEN', 24h)` 并终止后续外发，剩余已批任务留在 `APPROVED` 不重试 | ✅ 通过 |

另执行单元测试与混沌测试套件 `python -m unittest discover -s tests -p "test_dm_backend.py" -v`：**3/3 通过**（额外覆盖进程崩溃重启后的 `PROCESSING → FAILED_RETRYABLE` 恢复与外链/引流词拦截）。

---

## 3. 已知局限与下一步

1. 本轮所有压测均在 PC 端使用 `HighLatencyMockWorker` 与模拟 `412` 完成，**尚未接入真实 B 站 Cookie 或物理树莓派**（真机与真实平台联调留待树莓派在线及用户准备好备用小号后进行）。
2. 待 Atlas 复核合入 `main` 后，后续可在 `web/workbench` 新增一个极简「私信草稿审阅」标签页直连 `/api/drafts` 与 approve/reject 接口，方便日常一键放行。
