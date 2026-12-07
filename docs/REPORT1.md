# 实验三 A3：端云协同助手基础实验报告

## 1. 实验目标与范围

依据课程 PPT 第 35–42 页，运行课程提供的 A3 边缘云路由示例：简单问题在树莓派本地回答，知识类问题走云端；云端超时、返回错误或不可达时，退回本地并标记降级状态。本次先原样运行课程样例，再按真实 API 场景要求新增独立测试入口。未实施 `Defragmentation.md` 中的想法或课程进阶模块。

没有 API key 时，mock 只验证路由、超时和回退链路，不代表真实云端的回答质量、延迟或费用。另使用用户提供的 DeepSeek API key 完成一次真实云端请求；key 仅用于单次进程环境变量，没有写入代码、报告和输出文件。

## 2. 实验环境

| 项目 | 实际环境/结果 |
|---|---|
| 板型、系统、架构、Python | Raspberry Pi 4 Model B Rev 1.2；Debian 13.7；aarch64；Python 3.13.5 |
| 本地推理服务 | llama.cpp `7778397` 编译的 `llama-server`，监听 `127.0.0.1:8080`；健康检查返回 `{"status":"ok"}` |
| 本地模型 | Qwen3-0.6B-Q4_K_M，`~/models/Qwen3-0.6B-Q4_K_M.gguf`；SHA-256：`ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a` |
| 供电及板卡状态 | 正式测试前后 `vcgencmd get_throttled` 均为 `0x0`；测试开始 32.6 ℃、可用内存 3.1 GiB；测试完成后 31.1 ℃、可用内存 3.1 GiB |
| 云端 | DeepSeek API，模型 `deepseek-flash`；未将 key 保存到文件 |

## 3. 实验程序与部署

课程样例已部署到树莓派 `~/workspace/A3_edge_cloud_router`。课程 README、三个 MWE 和 `full/a3.py` 原样保留；本地 `piworkspace` 副本与远端样例的 SHA-256 一致。新增的 `real_cloud.py` 从 `DEEPSEEK_API_KEY` 环境变量读取密钥，提供真实 API 请求和失败回退入口，不改动课程样例。

课程 README 提到的 `setup/A3.sh` 不在当前 A3 样例目录中，因此手动完成 PPT 第 37 页的检查项：8080 健康接口可用、9099 可启动 mock、Python `urllib` 可用。HTTP 500 故障使用临时 `/tmp/a3_http500_check.py` 触发，临时脚本未放进项目目录。

各次运行的终端原始输出保存在 [A3 结果记录](../piworkspace/A3_edge_cloud_router/results/)；同一组结果也留在树莓派工作区的 `results/` 目录。

## 4. 实验步骤与结果

| 检查项 | 实测结果 |
|---|---|
| 本地模型健康检查 | `curl 127.0.0.1:8080/health` 返回 `{"status":"ok"}` |
| 本地回答 | “把灯打开”→“打开灯”；预热 2.48 s，回答 1.22 s |
| Mock 云回答 | 输出带 `【模拟云】` 前缀；设定延迟 0.8 s，实测 0.84 s |
| 正常路由（MWE） | 6/6 路由正确，0 次降级 |
| 慢云超时（MWE） | mock 延迟 5 s、客户端超时 2 s；6/6 路由正确，4 个知识题均回退到本地，程序正常结束 |
| 云端不可达（MWE） | mock 关闭；6/6 路由正确，4 个知识题均回退到本地，程序正常结束 |
| HTTP 500 | API 返回 HTTP 500 后路由为 `cloud→local(降级)`，本地回答成功，耗时 0.91 s |
| 15 题完整验证 | 15/15 路由正确；正常网络时 0 次降级；超时和断网回退均成功；代码中无明文 key |
| 真实 DeepSeek 云端 | “解释一下 TCP 三次握手，简洁回答”被路由到 `deepseek-flash`，收到真实云端回答，端到端 4.17 s；测试前后 `get_throttled=0x0` |

## 5. 数据与分析

| 指标 | 课程参考值 | 实测值 |
|---|---:|---:|
| 本地平均延迟（15 题） | 2.37 s | 1.59 s |
| Mock 云平均延迟（15 题） | 0.80 s | 0.80 s |
| 协同平均延迟（15 题） | — | 0.83 s |
| 路由正确率（15 题） | 15/15 | 15/15（100%） |
| 本地控制答案关键词命中 | — | 4/6 |
| 超时回退 | 成功并标记降级 | 成功；等待云超时 2.00 s 后本地回答用时 0.88 s |
| HTTP 500 回退 | 失败转本地 | 成功；0.91 s |
| 断网回退 | 成功并标记离线/降级 | 成功；本地回答用时 0.86 s，输出 `cloud→local(降级)`，完整脚本显示“离线模式，以下为本地答案”提示语 |
| 真实云调用 | 有 key 时调用真实 API | 1 次成功；4.17 s |

本地平均响应比课程参考值快 0.78 s，可能受软件版本、量化模型、CPU 状态和后台负载影响。Mock 平均值与参考值相同。关键词命中为 4/6，说明路由完全正确不代表本地短回答每条都满足关键词预期；课程脚本的汇总说明写“只统计控制类 5 题”，但其 15 题数据实际有 6 条设置了本地关键词，本报告按实际统计数 6 记录。

真实云测试只调用一次，用来确认 API 分支可达并记录一次端到端延迟，不构成真实云端答案质量或性能的统计比较；15 题平均延迟和对比数据来自 mock。DeepSeek 使用官方 OpenAI 兼容 Chat Completions API 和 `deepseek-flash` 模型名，详见 [DeepSeek Chat Completions API 文档](https://api-docs.deepseek.com/api/create-chat-completion/) 与 [模型和价格文档](https://api-docs.deepseek.com/quick_start/pricing/)。

## 6. 结论

A3 基础链路已在树莓派跑通：本地模型回答可用，规则路由在 15 题中全部正确；mock 正常、超时、HTTP 500 和云端不可达时均按预期处理；DeepSeek 真实云 API 分支成功返回一次回答。未配置到代码中的 API key 没有明文落盘。真实云端质量、真实云端平均延迟与费用尚未进行统计评估。

## 7. 复现方式

llama.cpp 源码位于 `~/src/llama.cpp`，构建目录为 `~/src/llama.cpp/build`，CMake 安装在 `~/workspace/buildenv`。若本地服务未运行，先启动模型服务：

```bash
nohup ~/src/llama.cpp/build/bin/llama-server \
  -m ~/models/Qwen3-0.6B-Q4_K_M.gguf \
  --host 127.0.0.1 --port 8080 -c 2048 --threads 4 \
  >/tmp/a3-server.log 2>&1 </dev/null &
```

确认 `curl 127.0.0.1:8080/health` 返回正常后，在 `~/workspace/A3_edge_cloud_router` 依次运行课程样例：

```bash
python3 mwe/step1_local.py
python3 mwe/step2_mock_cloud.py
python3 mwe/step3_route.py
python3 full/a3.py
```

真实云场景需要通过 shell 环境设置 `DEEPSEEK_API_KEY`，然后运行：

```bash
python3 real_cloud.py "解释一下 TCP 三次握手，简洁回答" --timeout 30
```

`real_cloud.py` 不打印或保存 key；不要将 key 写进脚本或报告。没有真实 key 时，继续用 mock 验证链路，不要把 mock 回答描述为真实云端结果。
