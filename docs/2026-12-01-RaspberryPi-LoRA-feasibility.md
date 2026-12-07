# 树莓派上的 LoRA：可行性、开源方案与最小验证

> 更改人：澄（Cheng，调研员）｜2026-12-01
>
> 协作模型登记：GPT‑6.1 Sol（用户指定）。复核人：Atlas，尚待复核。
>
> 范围：R3/R5 的 PC 文档调研；没有连接 Pi、安装训练环境、运行训练或更换模型。

## 1. 决策摘要

**研究问题：项目现有 Pi 4B 能否为 Qwen3‑0.6B 训练个性化 LoRA，并继续用 llama.cpp 推理？**

**结论：技术上有可尝试的路线，尚不能承诺在这台 Pi 上有可接受的峰值内存、耗时和效果。** 成熟的训练与部署组件存在；本轮没有找到与本项目板型、模型、内存、框架版本均对应的 Pi 训练实测。应把“框架支持”与“本项目跑通”分开。

| 路线 | 证据与限制 | 本项目建议 |
|---|---|---|
| Pi CPU：Transformers + PEFT 普通 LoRA | PEFT 明确映射 Qwen3；PyTorch 有 ARM64 包。FP32 底座仅权重约 **2.22 GiB**，另需激活、梯度和运行库内存 | 依赖最清楚的参考路线。若是 4 GB 板，只做短序列、有资源上限的试跑；8 GB 更值得尝试 |
| Pi CPU：PEFT + bitsandbytes 4-bit QLoRA | 本次固定版本的官方支持矩阵已列出 **Linux aarch64 CPU 的 QLoRA 4-bit 支持**；有 CPU NF4 解量化实现。没有本项目 Pi 4B 速度证据 | 低内存优先候选；必须先验证 ARM64 上完整前向、反向、更新和保存，不凭安装成功判定可用 |
| Pi CPU：llama-tq 直接训练量化 GGUF 的 LoRA | 分支文档明确支持 CPU、k-quants 和 LoRA，并提供训练/恢复/部署流程；独立分支，公开训练成绩主要来自 GPU | 与现有 Q4_K_M 最贴近的探索候选，成熟度低于 PEFT 生态；需独立验证 ARM CPU 和适配器兼容性 |
| PC RTX 4070 训练，Pi 推理 | PEFT、LlamaFactory、Unsloth 可作 PC 训练工具；经 GGUF 适配器或合并量化部署 | 工程成功率较高的后备方案。它证明 Pi 能运行个性化模型，不能当作 Pi 完成训练的成果 |
| 提示词/外部偏好记录 | 不改权重，已有 R2 对照题可承接 | 保留为效果对照，判断训练是否带来额外收益 |

**澄的建议：尊重“优先在 Pi 修改权重”的目标，先做一次有界的 Pi 训练探测。** 先核实总内存和依赖；8 GB 情形从普通 PEFT LoRA 建立对照，4 GB 情形优先探测 CPU QLoRA，并保留普通 LoRA 的短序列对照。llama-tq 作为另一条探索路线，避免同时引入多个训练后端。若端侧路线超出用户可接受的时间/内存，再把 PC 训练方案交给用户决定。

这是一份研究建议，不将 R3/R5 自动改为已批准的实施计划。下一阶段由用户决定：是否开始上板实验、可接受的单轮耗时、是否允许 PC 后备训练；Atlas 复核后汇总到计划和索引。

## 2. 本项目已知条件与证据等级

本报告用四种标记：**[资料]** 一手文档或源码明确支持；**[估算]** 在列出的假设下计算；**[既有实测]** 仓库已有结果；**[待验证]** 需要后续设备实验。它们不互相替代。

| 条件 | 当前能确认什么 |
|---|---|
| 板端环境 | **[既有实测]** [REPORT1.md 第 2 节](REPORT1.md)：Pi 4 Model B Rev 1.2、Debian 13.7、aarch64、Python 3.13.5 |
| 可用内存 | **[既有实测]** 当次推理实验前后可用内存约 3.1 GiB；**总内存未记载，不能据此断言是 4 GB 型号** |
| 现有推理链路 | **[既有实测]** llama.cpp `7778397`，Qwen3‑0.6B‑Q4_K_M；底座 GGUF SHA‑256 为 `ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a` |
| 训练底座来源 | **[待验证]** 现有 GGUF 对应的原始 HF revision、tokenizer 和量化过程尚未在报告中闭合记录；文件名相同不足以保证一致 |
| 训练硬件 | **[资料/待验证]** Pi 4 的 ARM CPU 路线可讨论；不能套用 CUDA、Intel XPU 或 Apple Metal 的训练成绩。Pi 5 更快也不等于获得 CUDA 支持 |
| PC 后备 | 用户原稿提到 RTX 4070；**[待验证]** 具体型号、显存、系统和驱动没有在本轮核验 |
| 本轮执行 | 澄只在 Windows PC 检查公开资料、固定源码、算术与文档；没有新增板端性能数字 |

研究依赖也包括主工作区尚未提交的 `AGENTS.md`、`HANDOFF.md`、`PLAN.md` 和需求台账；它们用于理解当前边界，不复制为训练授权。本分支基线为 `a3e468e`，因此部分讨论材料不会随工作树自动带入。

## 3. LoRA 为什么仍然可能耗内存、耗时间

**[资料]** LoRA 冻结底座矩阵，只训练低秩增量：`W' = W + (alpha/r) BA`。SFT 描述用示范答案监督学习的方式，LoRA 描述如何参数化可训练权重，两者可以一起使用。QLoRA 再把冻结底座量化，训练的仍是浮点适配器。[S1][S2]

**冻结不是跳过计算。** 对分布在多层的适配器求梯度，通常仍需通过中间层反传输入梯度；只是不用为全部底座参数保存权重梯度和优化器状态。因此“只训练约百万参数”不意味着计算量缩到原模型的千分之几。梯度检查点减少激活存储，但会重算前向，用时间换内存。

**已有 Q4_K_M GGUF 也不自动等于 QLoRA 训练底座。** bitsandbytes NF4 与 GGUF k-quants 是不同格式、不同内核。普通 PEFT 路线优先从原始 Hugging Face 权重和对应 tokenizer 加载；即使某版本 Transformers 可以读取 GGUF，也必须核验设备、量化类型和训练反向是否保持量化，不能凭文件大小推定训练内存。llama-tq 则是另外实现了量化 GGUF 的训练路径。[S3][S5][S8]

### 3.1 按真实 Qwen3 形状估算

**[资料]** 固定的官方配置：28 层，hidden size 1024，16 个 Q heads，8 个 KV heads，**head_dim 128**，MLP 中间维度 3072，词表 151936，输入/输出 embedding 共享。Q 的输出维度为 `16 × 128 = 2048`，不能把所有投影都当成 `1024 × 1024`。[S4]

**[估算]** 每个线性层的 LoRA 参数量为 `r × (in_features + out_features)`。rank 取 8、无额外 bias 和其他可训练模块：

| 目标模块 | 可训练参数 | FP32 适配器权重 | FP32 AdamW 基本状态合计 |
|---|---:|---:|---:|
| 28 层 q_proj + v_proj | 1,146,880 | 4.375 MiB | 17.5 MiB |
| 28 层 q/k/v/o 四投影 | 2,293,760 | 8.75 MiB | 35 MiB |
| 上述四投影 + gate/up/down 三个 MLP 投影 | 5,046,272 | 19.25 MiB | 77 MiB |
| 仅最后 4 层 q_proj + v_proj | 163,840 | 0.625 MiB | 2.5 MiB |

这里 AdamW 合计按参数、梯度、一阶矩、二阶矩各 4 bytes，即 `16 bytes/可训练参数`；不含临时 buffer、优化器实现额外分配和框架开销。保存为 F16 的适配器约为 FP32 权重体积的一半，实际文件另含元数据。

完整底座按配置和官方模块结构合计 **596,049,920 参数**：

| 只算常驻权重的情形 | 估算体积 | 使用边界 |
|---|---:|---|
| 全部 FP32 | 2.2205 GiB | 普通 CPU LoRA 的清楚起点；不是总训练内存 |
| 全部 FP16/BF16 | 1.1102 GiB | 仅字节数；不能保证 Pi 4 的训练算子支持、速度和数值稳定性 |
| 每个参数理想地都占 4 bit | 0.2776 GiB | 仅理论下界；未计量化元数据、未量化模块及临时解量化 |
| 仅 7 类线性层 4 bit，embedding/归一化保持 FP32 | 约 0.7849 GiB | 接近一种常见 QLoRA 加载假设；仍未计 scales、激活、适配器及解量化峰值 |

词表较大，且共享 embedding 有 **155,582,464 参数**，若保持 FP32，单这一块约 0.580 GiB。不能简单把整个模型的内存除以 8，当作 QLoRA 实际用量。

还要加上激活、attention 中间量、tokenizer/Python/PyTorch、数据与加载过程临时副本。仅 `[batch=1, length=128, vocab=151936]` 的完整 FP32 logits 就约 **74.19 MiB**，长度 256 时约 **148.38 MiB**；loss 及其反向还可能另分配张量。短序列和只对 assistant 答案计算 loss 都应明确记录，不能把标签掩码当作所有计算都被省掉。

因此，**[估算]** 4 GB 板做 FP32 普通 LoRA 的余量有限，8 GB 更宽裕；2 GB 板不适合这条 FP32 路线。这不是对 QLoRA 或 llama-tq 的硬性容量判决，它们需测实际峰值。减少 rank 主要节省适配器状态，缩短序列、减少参与反传的层数和优化激活存储，往往更影响峰值。

计算输入、公式假设及结果保存在 [证据 JSON](research/2026-12-01-lora-evidence.json)。这些数字由 PC 上的 Python 标量计算得到，没有加载模型。

### 3.2 耗时怎样估计才可信

**[待验证]** 目前不能报“Pi 一轮需要几分钟/几小时”。首先固定序列长度、线程数、micro-batch、梯度累积、优化器与量化后端；分别记录加载耗时及不少于 10 个更新步骤的耗时，并区别 token micro-step 与 optimizer step。

对不打包、单样本 micro-batch 的方案，可先用：

`更新次数 ≈ ceil(每轮样本数 / 梯度累积数) × epoch 数`

`预计总时长 ≈ 加载 + 更新次数 × 实测每次更新耗时 + 验证 + 保存`

若每条样本长度不同、启用 packing 或改变梯度检查点，此推算需重测。示例：100 条数据、累积 4、3 epoch 约 75 次更新；它只是次数估算，不能代入其他 CPU 的速度。峰值内存需覆盖**加载、第一次 optimizer.step、验证、保存和重新加载**，而非只读训练稳定阶段的 RSS。

## 4. 可以采用的成熟开源组件

下表的“成熟”是组件生态和用途判断，不表示它们都已在 Pi 4 上跑过本项目任务。固定源码版本和证据位置见第 8 节及 JSON。

| 项目 / 许可证 | 本次核实的能力 | 在本项目中的位置与限制 |
|---|---|---|
| [Transformers](https://github.com/huggingface/transformers) + [PEFT](https://github.com/huggingface/peft)，均 Apache‑2.0 | Qwen3 模块实现；PEFT 默认 LoRA 映射含 q_proj/v_proj；适配器保存/加载生态完整 | **优先参考组件**。CPU FP32 普通 LoRA 不要求 CUDA 或 bitsandbytes；ARM64 包兼容和峰值仍需 Pi 实测 |
| [bitsandbytes](https://github.com/bitsandbytes-foundation/bitsandbytes)，MIT | 固定 README 的 Linux aarch64 CPU 行将 QLoRA 4-bit 列为支持；CPU 源码有 NF4/FP4 解量化实现 | **省内存候选**，配合 PEFT。部分优化走 AVX512BF16，Pi 不具备该指令；官方支持不能换算成 Pi 性能保证，也不能保证反向的解量化临时张量很小 |
| [LlamaFactory](https://github.com/hiyouga/LlamaFactory)，Apache‑2.0 | 统一数据、LoRA/SFT、模型支持和训练配置，README 列出 Qwen3 系列 | **PC 训练流程优先候选**，比从零搭建数据/训练流水线省事。默认 GPU 示例、混合精度和可选加速依赖不能原封不动搬到 Pi；CPU 配置仍需按固定版本验证 |
| [Unsloth](https://github.com/unslothai/unsloth)，Apache‑2.0 | 有训练、量化、导出及 Qwen 示例生态；当前 README 已宣传 CPU 等多后端 | **PC GPU 后备候选**。不能沿用“它只能用 NVIDIA GPU”的旧结论；本轮也未核到 Pi 4B + Qwen3‑0.6B 的完整训练实测，因此不将其列为 Pi 首选 |
| [llama.cpp](https://github.com/ggml-org/llama.cpp)，MIT | 推理、PEFT LoRA→GGUF 转换、适配器加载；本项目已用其推理 | **部署首选组件**。要核验本项目旧构建 `7778397` 的 LoRA 能力。当前训练示例另见下节，不能因能加载 LoRA 就断言能训练 LoRA |

PyTorch 官方 Pi 教程说明可用 ARM64/aarch64 pip 包，但该教程展示的是推理。它支持“可安装 PyTorch”的判断，不证明 Qwen3 LoRA 的内存/训练速度。[S9]

环境建议：未来在 Pi 单独建训练 venv，先核验 Python 3.13 + aarch64 对 torch、tokenizers、safetensors、bitsandbytes 的 wheel 覆盖和最低版本约束；不要求修改现有 A3 推理环境。固定一组实际跑通的版本再冻结依赖，**本报告中的源码 SHA 是研究引用，不是一套已验证可共装的依赖锁文件**。

## 5. 需要特别区分的开源路线与旧教程

### 5.1 llama.cpp：旧 LoRA 示例被删除，但如今有新的训练示例

**[资料]** PR [#8669](https://github.com/ggml-org/llama.cpp/pull/8669) 移除了旧 `finetune` 和 `train-text-from-scratch`。只引这条历史记录，再宣称“现在 llama.cpp 没有训练”也不准确。

本次固定提交 `5b1ba66` 的 `examples/training/README.md` 明确描述新的训练示例：FP32、有限硬件、开发中，并提到 Llama 3.2 1B 在 24 GB 内存下工作的例子。`finetune.cpp` 设置 `llama_opt_param_filter_all`，保存整个模型，并没有展示创建/只优化新 LoRA 矩阵的入口。[S6]

**判断：它不是现成的 Pi 4 + Qwen3 Q4 LoRA 成熟 pipeline。** 其中的 24 GB 是特定示例结果，也不能直接作为所有模型的内存下限。旧教程的可执行文件名、旧适配器格式和当前实现必须分别核对。

### 5.2 llama-tq：最贴近“原 GGUF 上端侧训练”的探索候选

**[资料]** [LL4nc33/llama-tq](https://github.com/LL4nc33/llama-tq) 是 llama.cpp 的独立 MIT 分支。固定提交 `f572e73` 的 `docs/finetune.md` 明确说明：冻结量化底座、创建 LoRA、CPU 可训练、输出 `.lora.gguf`；`-ngl 0` 保持 CPU 图，支持梯度检查点与恢复。[S8]

它的文档比一篇“Pi 能跑 LoRA”的博客更接近可复核实现，但公开效果/耗时表主要是 RTX 2060/5090。**[待验证]** ARM64 编译与 CPU backward、Qwen3‑0.6B 支持、峰值、速度和适配器在上游 llama.cpp 的兼容性。不能把分支的 GPU 数字移给 Pi，也不能假定分支新参数存在于本项目旧二进制。

后续授权后可据此起草一次探测命令；以下是**未执行的候选命令**，路径和参数以固定分支 `--help` 再核验，`train-probe.jsonl` 需事先准备足够多的有效样本：

```bash
# 在独立构建的 llama-tq 内执行；不要替换 A3 正在用的 llama.cpp。
./build/bin/llama-finetune \
  -m /path/to/Qwen3-0.6B-Q4_K_M.gguf \
  -f /path/to/train-probe.jsonl -o /path/to/probe.gguf \
  --lora-train-target '^blk\.[0-9]+\.attn_(q|v)\.weight$' \
  --lora-train-rank 8 --lora-train-alpha 16 \
  -ngl 0 -t 4 -c 128 -b 128 -ub 128 \
  -opt adamw -lr 1e-4 --epochs 1 -val-split 0 \
  --grad-checkpoint --stop-after 10 --reasoning off
```

这里 10 指分支定义的 context windows，不直接当作 10 个 PEFT optimizer steps。分支关闭训练 mmap、采用 F32 KV cache；量化文件能装入推理内存，仍不表示训练一定装得下。纯文本模式训练所有 token，聊天 JSONL 可掩码只训练 assistant；训练与服务的 thinking 设置必须一致。最终效果评测用事先独立留出的题，不能依赖探测命令的 `-val-split 0`。

### 5.3 Alpaca-LoRA 的“能在 Raspberry Pi 上跑”不是 Pi 训练证据

**[资料]** [tloen/alpaca-lora](https://github.com/tloen/alpaca-lora) 的 README 把“模型能在 Raspberry Pi 运行”和“单张 RTX 4090 几小时训练”分别说明。它适合学习经典 LoRA 流程，不是 Qwen3/ARM64 的现成配方；本次核到的仓库末次提交为 2023-04-18。[S10]

这也是本轮主动寻找的反例：**推理地点不能代替训练地点**。同理，Jetson、Apple Silicon、PC CPU 的结果可作算法/工程参考，均不能记成 Pi 4 实测。

## 6. 训练后怎样回到现有 Pi 推理链路

### 6.1 分离适配器：优先尝试

**[资料]** PEFT 训练产物通常包括 `adapter_config.json`、`adapter_model.safetensors`；llama.cpp 的 `convert_lora_to_gguf.py` 接受这些产物、原始底座配置及目标输出类型。[S5]

```bash
# 未来执行示例；转换脚本与依赖必须固定，并先在 PC 核对 --help。
python /path/to/llama.cpp/convert_lora_to_gguf.py /path/to/adapter \
  --base /path/to/original-hf-base-config \
  --outfile /path/to/personal-lora-f16.gguf --outtype f16

# 板端候选：先验证本项目旧构建是否支持，不直接覆盖原服务。
/path/to/llama-server \
  -m /path/to/Qwen3-0.6B-Q4_K_M.gguf \
  --lora /path/to/personal-lora-f16.gguf
```

converter 的 `--base` 只需对应的 HF 配置文件，不意味着必须为**转换适配器**再加载完整底座。适配器转换轻量与训练底座加载是两件事。

**[待验证]** 底座 revision、词表、tokenizer、chat template、目标模块命名、rank/alpha 缩放和量化偏差全部一致。初次采用标准 LoRA：q/v 目标、无额外 embedding/lm_head 训练、无 DoRA/特殊初始化变体，减少跨格式转换变量。先比较 HF “未加载/已加载适配器”的确定性结果，再比较 GGUF 对照；不要只看服务启动成功。

好处是保留原模型、用小文件切换个性化版本；代价是增加 LoRA 推理计算与兼容性检查。**[待验证]** 额外延迟和 RSS，不能预先声称没有开销。

### 6.2 合并再量化：后备部署路径

如果分离适配器转换/加载不可靠，可在原始浮点 HF 底座上合并 LoRA，再转换浮点 GGUF、量化 Q4_K_M。避免在已经量化的旧底座上反复叠加、量化多个代际。此路线增加整份模型的存储、传输和合并内存需求；Q4 量化后还要重评质量。

如果权重更新来自 Pi，PC 仅负责格式转换/合并，可以如实写“Pi 训练、PC 打包、Pi 推理”；不能把 PC 打包写作 Pi 完成全部流程。每版至少记录代码提交、底座 HF revision 与 GGUF hash、adapter hash、tokenizer/template、训练地点、训练参数、转换器提交和量化命令。

## 7. 建议的最小实验与通过条件（尚未执行）

### 7.1 可行性探测

| 阶段 | 输入/固定条件 | 观测 | 通过条件与失败后动作 |
|---|---|---|---|
| P0 环境核验 | 现有 Pi；记录 `free -h`、`uname -m`、OS/Python、`vcgencmd get_throttled`、温度、存储余量；另建训练环境 | MemTotal、包版本、是否有 ARM64 wheel、实际后端、可训练模块清单 | 不改变 A3 推理基线；拿到可复现的训练环境。导入失败归为依赖失败，不归为算法不可行 |
| P1 一步训练 | 同一底座与固定短样本，batch 1、总 token 长度 128、r=8、q/v、alpha=16、普通 AdamW；CPU 从 FP32 起步，QLoRA 另列 NF4 设置 | 加载/前向/反向/首次 step 峰值、loss、有效监督 token 数、梯度有限性、参数差异 | 答案未被截断成零监督 token；完整反向与更新成功；底座冻结、至少一个 LoRA 张量更新；adapter 能保存、重载。默认初始化可能首步只有 B 更新，不能强求 A/B 都变 |
| P2 资源探测 | 适量不同措辞的短样例，固定 seed 与线程；预热后至少 10 次更新；累积 1 起步 | 每步时间、tokens/s、进程峰值 RSS、系统 MemAvailable/Swap、主缺页、温度与 throttled | 无 OOM、无新欠压/降频标志；重载成功。峰值覆盖保存。若出现持续 swap 抖动，应缩规模或结束探测，不能称稳定可用 |
| P3 部署闭环 | P2 产物 + 对应底座；HF 原版/适配版与 GGUF 原版/适配版分组 | 目标张量/缩放匹配、固定题输出、RSS、延迟；适配器移除后的回退 | 小样本记忆任务证明梯度/部署有效；同一服务可回到原版；这一步仍不证明泛化 |

**澄提出的探测预算**：首次路线在环境可导入后，训练探测墙钟上限 30 分钟；单次更新若超过 5 分钟，记录结果后先停在可保存边界。建议为系统留至少 512 MiB MemAvailable 余量并同时看换页趋势。这些是保守的实验停止条件，不是课程硬指标，也不是对最终训练时间的预测；实施前可由用户/Atlas 调整。超时/OOM 本身是有效结果，应保留命令、stderr 和失败阶段。

若普通 LoRA 不合适，按原因调整：加载内存不足优先量化底座；激活峰值高则缩到 64/128 token、梯度检查点或只在最后 4 层注入 LoRA。最后 4 层是缩范围的研究变体，可能降低表达能力，且须检查实际 autograd 图，避免因为输入梯度钩子仍让全部前层参与反传。若是 CPU 耗时过长，减少 rank 通常无法按参数比例提速。

### 7.2 有效性对照

在可行性探测通过后，再考虑 50–100 条经过用户认可、聚焦一种语言偏好的训练例；按语义/问题簇预先划分训练、调参验证与最终留出题，近似改写不能横跨集合。数据量与划分属于实验建议，不是既有数据。

保持同一底座、推理程序、解码、thinking 设置和题目，至少比较：**原提示词原版、候选提示词原版、同一候选提示词 + LoRA**。这样才能判断训练比提示词多带来了什么。沿用 [R2 题集和盲评草案](2026-12-01-R2-questions.md)，另留一批完全未参与选参数的最终题。LoRA 不能自动解决 0.6B 模型知识和推理能力的上限。

| 观测项 | 建议验收方式 |
|---|---|
| 训练/加载可行 | P1–P3 的硬件、完整命令、退出码、日志和产物 hash 齐全 |
| 语言偏好收益 | 用户匿名逐题判分，并记录喜欢/不喜欢的具体理由；训练 loss 下降不作为效果验收 |
| 能力保留 | 动作方向、否定指令、短答长度、错误自述等控制项分列；若沿用课程路由 15 题，报告它主要检查规则路由，不把 15/15 等同模型能力保留 |
| 开销 | 相同题与服务条件下记录加载、推理延迟、RSS；训练单独报告总时长、峰值、步数、token 数和供电状态 |
| 重复性 | 可行性探测可先一次；关键性能复测建议至少 3 次报中位数/范围。尚未取得测量前不填数字 |

记录表预留：

| 设备 / MemTotal | 框架/底座 revision | 序列/模块/rank | 更新数/训练 token | 峰值 RSS / 最低可用内存 | 每步中位数 / 总耗时 | 盲评/控制项 | 状态 |
|---|---|---|---|---|---|---|---|
| 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 未执行 |

## 8. 来源、固定版本与复核入口

访问/核对日期均为 **2026-12-01**。下列固定提交用于复查这份报告的能力判断；在线文档会变化，不能代替实际环境锁版本。[证据 JSON](research/2026-12-01-lora-evidence.json) 保存了完整仓库 SHA、许可证、文件 URL、摘录行号、规范化 UTF‑8 文本 SHA‑256、官方模型配置和计算结果。截取片段不能替代整文件语境。

| 编号 | 一手来源与定位 | 支持的结论 |
|---|---|---|
| S1 | [LoRA 原论文](https://arxiv.org/abs/2106.09685)，方法部分 | 冻结底座、低秩可训练增量；不提供本项目 Pi 的速度保证 |
| S2 | [QLoRA 原论文](https://arxiv.org/abs/2305.14314)，NF4 与低秩适配方法；[PEFT 映射源码，7276f64，第 89 行](https://github.com/huggingface/peft/blob/7276f64b795b4b71a4b96f70b44f6b060455f4f1/src/peft/utils/constants.py#L89) | 量化底座训练适配器；Qwen3 默认 LoRA q/v 模块 |
| S3 | [bitsandbytes README，d6755b6，第 100–108 行](https://github.com/bitsandbytes-foundation/bitsandbytes/blob/d6755b6c7fd6e8b1130bbcbe5788985877c4d1b6/README.md#L100)；[CPU ops 第 139 行及第 243 行](https://github.com/bitsandbytes-foundation/bitsandbytes/blob/d6755b6c7fd6e8b1130bbcbe5788985877c4d1b6/bitsandbytes/backends/cpu/ops.py#L139)；[安装文档 CPU 节](https://huggingface.co/docs/bitsandbytes/v0.50.2/en/installation#cpu) | ARM64 CPU QLoRA 支持声明、NF4 解量化；AVX512BF16 优化有硬件条件 |
| S4 | [官方 config，c1899de](https://huggingface.co/Qwen/Qwen3-0.6B/blob/c1899de289a04d12100db370d81485cdf75e47ca/config.json)；[Transformers 投影源码，6e80809，第 217–230 行](https://github.com/huggingface/transformers/blob/6e8080971c92aad57e61a62c4e684f7d7d3ab27f/src/transformers/models/qwen3/modeling_qwen3.py#L217) | 层数/词表/共享 embedding/head_dim 与真实投影形状 |
| S5 | [llama.cpp 转换器，5b1ba66，第 282–339 行](https://github.com/ggml-org/llama.cpp/blob/5b1ba66b59ef0e53d614ef525e6c1541855d3ca2/convert_lora_to_gguf.py#L282)；[LoRA 推理说明](https://github.com/ggml-org/llama.cpp/blob/5b1ba66b59ef0e53d614ef525e6c1541855d3ca2/tools/completion/README.md) | PEFT→GGUF 接口、--base/--outtype、分离适配器推理；不是训练支持证据 |
| S6 | [上游训练 README，5b1ba66](https://github.com/ggml-org/llama.cpp/blob/5b1ba66b59ef0e53d614ef525e6c1541855d3ca2/examples/training/README.md)；[finetune.cpp 参数过滤器](https://github.com/ggml-org/llama.cpp/blob/5b1ba66b59ef0e53d614ef525e6c1541855d3ca2/examples/training/finetune.cpp#L79)；[旧示例删除 PR #8669](https://github.com/ggml-org/llama.cpp/pull/8669) | 旧示例与现有 FP32 开发中示例不是同一条路线 |
| S7 | [LlamaFactory README，1dd33ba](https://github.com/hiyouga/LlamaFactory/blob/1dd33bae0f560f05549a9fd9a9492348ee2589a6/README.md)；[Unsloth README，b2c3842，Features](https://github.com/unslothai/unsloth/blob/b2c38420964dda2388e43ad5a2a26beb648aaa52/README.md#L88) | 训练流水线候选与多后端声明；不提供 Pi 4 本项目实测 |
| S8 | [llama-tq docs/finetune.md，f572e73](https://github.com/LL4nc33/llama-tq/blob/f572e7348edafba2df338a50e3fd8403b8855d4b/docs/finetune.md)，Quick start、Options、What gets a gradient、Results | 量化 GGUF LoRA、CPU、恢复与限制；Results 的硬件主要是 GPU |
| S9 | [PyTorch 官方 Pi 4/5 教程](https://docs.pytorch.org/tutorials/intermediate/realtime_rpi.html)，Installation 节 | ARM64 系统与 pip 包；原教程是视觉推理，不是 LoRA 训练基准 |
| S10 | [Alpaca-LoRA README，8bb8579](https://github.com/tloen/alpaca-lora/blob/8bb8579e403dc78e37fe81ffbb253c413007323f/README.md)，开头两段与 Training | Pi 推理和 RTX 4090 训练分开陈述 |

### 提交给 Atlas 的抽查建议

最影响取舍的来源是 **S3 的 ARM64 CPU QLoRA 支持矩阵**：请同时核查整张表的表头、CPU 行和脚注，并在未来实验中找到一个完整反向/更新成功或失败的实例。它足以否定“ARM CPU 绝对不能 QLoRA”的过时断言，不足以证明 Pi 上速度可用。

本轮已做的反例核查：S6 表明“旧 finetune 被删”不等于“当前上游无训练入口”；S10 表明“Pi 运行 LoRA 模型”不等于“Pi 训练”；S3 的 CPU 代码表明指令集优化有条件，不能把 x86 优化结论移到 Pi。尚无另一位成员的独立复核，不标为已验收。

成员登记提案：澄（Cheng）／GPT‑6.1 Sol（用户指定）／LoRA 与端侧训练调研／视频可用“带着尺子和实验簿测算资源的研究员”形象；这是本项目自定角色，不冒充网络流行模型人格。共用 `personalities.md` 当前由其他工作保管，登记由 Atlas 汇总。
