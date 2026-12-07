# 我的小树莓 / myMissRaspbi

> 基于 **Raspberry Pi 4B + `Qwen3-0.6B`** 的端云协同轻量 AI 助手与评测实验项目。

「我的小树莓（myMissRaspbi）」起源于嵌入式系统课程实验，探索如何在一台 **4 GB 内存的树莓派 4B** 上离线运行不到 400 MB 的本地小模型，并与云端模型协同工作：断网也能由本地小树莓兜底应答，复杂任务再路由至云端，同时通过公开偏好盲评与系统提示词 / 微调实验，逐步打磨更贴近人类直觉的交互体验。

---

## 核心模块与已完成实测

| 模块 | 说明 | 入口 |
|---|---|---|
| **公开回答盲评静态站** | 纯静态页面（可部署 GitHub Pages）+ Cloudflare Workers 边缘免账号收集 + PC 端异步拉取与本地私有揭晓，零 PC 服务器负载；收录 68 道树莓派真机实测差异回答对 | [site/public-ballot/](site/public-ballot/index.html) · [说明](docs/2026-12-07-public-ballot-guide.md) |
| **A3 端云协同路由基线** | 树莓派 4B 实跑 `Qwen3-0.6B-Q4_K_M`（`llama.cpp`），固定 15 题规则路由 15/15 命中，完整验证超时、HTTP 500 与断网本地回退 | [REPORT1.md](docs/REPORT1.md) |
| **KV Cache 复用与精度实测** | 实测 `f16 / q8_0 / f8_e4m3 / q4_1 / q4_0` 五档精度与硬盘持久化：`f16` 40/40 零损失且 730-token 长前缀提速 15×；实证 `q4_0/q4_1` 在 0.6B 模型上严重崩坏 | [实测报告](docs/2026-12-07-Pi-KV-cache-reuse-and-precision-study.md) · [实验脚本](scripts/run_pi_kv_cache_exp.py) |
| **PC 推理与明评工作台** | 本机浏览器管理 v2 题集、连接树莓派异步执行批次、断线重连续传、本地自动裁判与明评总集 | [web/workbench/](web/workbench/README.md) · [题集格式](docs/WORKBENCH_INPUT_FORMAT.md) |
| **异步消息队列后端与压测** | 基于 Python + SQLite（WAL）的解耦异步队列，支持防抖合并、幂等去重、严格人工审阅放行与风控熔断，通过 32 并发源 3–25 秒长尾高延迟实测 | [scripts/dm_backend/](scripts/dm_backend/store.py) · [压测报告](docs/2026-12-07-dm-backend-design-and-stress-report.md) |
| **端侧 LoRA 原理与可行性** | 面向零基础读者的 LoRA 讲解与 4 GB 树莓派训练/推理内存评估 | [原理科普](docs/2026-12-01-LoRA-basics-and-pi-train-vs-infer.md) · [可行性分析](docs/2026-12-01-RaspberryPi-LoRA-feasibility.md) |

---

## 快速本地预览

### 1. 预览公开盲评静态站 + 本地收集器联调
```powershell
python scripts/local_ballot_test_server.py
# 打开浏览器访问 http://127.0.0.1:8788/
```

### 2. 在公开仓运行消息后端测试
```powershell
python -m unittest discover -s tests -p "test_dm_backend.py" -v
```

### 3. 在完整开发仓启动工作台或验证盲评管线

工作台启动时会加载开发仓中的 `scripts/serve_r2_ballot.py`。盲评管线测试会从原始实验归档重建题池，并读取私有对照表核对揭晓结果。以下命令需要在包含这些文件的完整开发仓根目录运行。

```powershell
python web/workbench/serve.py
# 打开浏览器访问 http://127.0.0.1:8766/（无树莓派时可在网页切换为本机 mock 体验）
```

```powershell
python -m unittest discover -s tests -p "test_public_ballot_pipeline.py" -v
```

---

## 安全与使用提示

- **树莓派安全关机**：完成板端操作后，请由人类在树莓派终端手动执行 `sudo shutdown -h now`（或重启 `sudo reboot`），**待绿灯完全熄灭后再断电**，避免 SD 卡文件系统损坏。
- **凭据隔离**：所有云端 API Key、Cloudflare 拉取密钥与私有盲评映射密钥均仅通过环境变量或本地私有目录注入，绝不提交至本公开分支。
- **分支说明**：本分支仅包含面向外部读者与 GitHub Pages 的公开可复现代码、技术报告与匿名题池；项目内部协作日志、未公开草稿与盲评对照密钥保留在私有开发仓库中。

## AI使用声明

这毕竟是从课程项目出发的探索，课程选题初衷是“端云协同”功能，一开始也没想到这个“云”会开放给全世界网友。额外功能的代码几乎全部由AI生成，人类负责提需求、设计实验和验收。不过，人类作为碳基小模型，也没有自信作为传统程序员独立写一个绝对不出bug的后端啦。大家玩的开心就好！
