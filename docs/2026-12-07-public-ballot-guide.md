# 公开偏好盲评静态站与 PC 异步拉取方案说明

> 更改人：星影（Gemini 4 Neon）｜2026-12-07 10:20 +08:00
> 任务编号：AGY-03｜分支 `agy/xingying-public-ballot`｜工作树 `.worktrees/xingying-public-ballot`｜基线 `9173218`

---

## 1. 架构设计：零 PC 服务器压力的公开收集闭环

为避免 B 站等公开平台流量直接冲击本机 PC，同时让没有 GitHub 账号的普通网友 30 秒内无门槛参与盲评，本方案将公开盲评拆成三段完全解耦的链路：

1. **GitHub Pages 纯静态前台（[site/public-ballot/](../site/public-ballot/index.html)）**
   - 顶部提供 **30 秒友好项目介绍**（面向普通网友与 B 站观众）+ **可折叠硬核技术参数、实验透明与隐私声明**（面向开源/简历读者）。
   - 内置 [public-pool.json](../site/public-ballot/data/public-pool.json)：仅收录树莓派 4B 真实运行归档中两条回答确有文字差异的 **68 道真机题**（`R2-100` 59 题 + `R2-ABL-10` 9 题），零模拟题，且经脚本断言绝不泄漏系统提示词或 `A/B` 身份。
   - 零登录注册：浏览器本地生成匿名访客 ID，抽题顺序与每题左右显示位置均在本地随机化并持久化在 `localStorage`，防位置偏差、刷新不丢进度；支持「符合度 / 喜好度」双维度独立投票与文字理由批注。
   - 零丢票兜底：支持在线一键提交，也随时可「导出 JSON」或「一键复制评票文本」。
2. **边缘免费收集端点（[site/collector-worker/](../site/collector-worker/README.md)）**
   - 基于 Cloudflare Workers + KV（免费档每日 10 万次请求），仅开放：
     - `POST /api/submit`：公开提交接口，做 CORS、128 KiB 载荷上限、字段 Schema 与每题 SHA-256 格式校验后写入 KV；
     - `GET /api/pull`：强鉴权拉取接口（需 `Authorization: Bearer <ADMIN_PULL_TOKEN>`），仅限 PC 端管理员拉取，普通访客返回 `401`。
3. **PC 端异步拉取与私有揭晓汇总（[scripts/pull_public_ballot.py](../scripts/pull_public_ballot.py)）**
   - 支持从 Worker `/api/pull` 分页拉取，也支持从本地目录 `--from-dir` 导入网友离线导出的 `.json` 文件。
   - 逐条校验 `pair_id` 与 `content_sha256`（拦截伪造或篡改内容），幂等写入本地 SQLite（`public-ballot.sqlite3`）与只追加 JSONL（`submissions.jsonl`）。
   - 按 `(participant_id, pair_id)` 保留最新一次有效选票（同一访客补评后二次提交不会重复计票）。
   - **仅在 PC 本地**读取 `piworkspace/R2-100/ballot-key.json` 与 `piworkspace/R2-ABL-10/ballot-key.json`，结合每票 `presentation.flipped` 还原真实 `A / B` 归属，自动输出 `summary.json` 与可读报表 `summary.md`。

---

## 2. 上线部署清单（待用户绑定 GitHub 与 Cloudflare 账号）

### 第一步：发布静态页到 GitHub Pages
1. 在 GitHub 新建仓库（或关联已有仓库），将本仓库 `main` 推送上去。
2. 在 GitHub 仓库 `Settings → Pages → Source` 选择 **GitHub Actions**。
3. 仓库已内置 [.github/workflows/deploy-public-ballot.yml](../.github/workflows/deploy-public-ballot.yml)，推送 `site/public-ballot/**` 或手动点 `Run workflow` 即可自动发布到 `https://<用户名>.github.io/<仓库名>/`。

### 第二步：上线 Cloudflare Worker 免账号收集端点（可选，推荐）
按 [site/collector-worker/README.md](../site/collector-worker/README.md) 四条 `wrangler` 命令部署，并将生成的 `/api/submit` 地址填入 `site/public-ballot/config.js` 后重新推送一次即可启用「免账号一键提交」。未配置时静态页仍可正常运行（提交按钮自动切换为导出 JSON）。

### 第三步：PC 端拉取与查看汇总
```powershell
# 1. 从云端 Worker 拉取并汇总（结果生成在 build/public-ballot-pull/summary.md）
$env:BALLOT_PULL_TOKEN = "<你在 Cloudflare 设置的密钥>"
python scripts/pull_public_ballot.py --pull-url "https://<你的Worker地址>/api/pull"

# 2. 或导入网友离线导出的 JSON 目录
python scripts/pull_public_ballot.py --from-dir .\received-ballots
```

---

## 3. 本地复现与验收记录（2026-12-07 实测）

1. **公开题池生成与防泄漏校验**：
   - 运行 `python scripts/build_public_ballot_pool.py` 生成 68 对真机差异题（`R2-100` 59 + `R2-ABL-10` 9），`public-pool.json` SHA-256 为 `fe648e06bb3310ddbb9841126158e7da8fe49dc1d0e8c18e5ac296c347756c94`，断言无系统提示词或 `ballot-key` 泄漏。
2. **自动化集成测试（`tests/test_public_ballot_pipeline.py`）**：
   - 覆盖 68 题池校验、未鉴权 `/api/pull` 拒绝（HTTP 401）、随机左右翻转还原、同访客二次提交覆盖去重、分页游标拉取、二次拉取幂等性、篡改 `content_sha256` 拒收、离线 JSON 目录导入及私有 `A/B` 揭晓，**2/2 全部通过**。
3. **本地模拟服务 + CLI 端到端拉取实测**：
   - 启动 `scripts/local_ballot_test_server.py`（模拟静态托管 + Worker 接口），模拟多位访客提交并调用 `scripts/pull_public_ballot.py --pull-url http://127.0.0.1:8788/api/pull` 完成全链路拉取、校验、解码与 `summary.md` 生成。
4. **已知未覆盖项**：
   - 本轮尝试通过 Chrome DevTools 浏览器子代理打开本地页面时，本机 Chrome 未开启远程调试端口（缺少 `DevToolsActivePort`），故尚未完成真实 Chrome 交互截图验收；用户可在浏览器直接运行 `python scripts/local_ballot_test_server.py` 后访问 `http://127.0.0.1:8788/` 手动点测并预览视觉效果。
