"""Pi-side KV cache reuse & precision benchmark for Qwen3-0.6B on llama-server.

Runs in an isolated port (default 8082) with -np 1 so any existing llama-server
on port 8080 is left completely untouched.

Measures:
1. Server RAM footprint (VmRSS / VmHWM) for each KV precision (f16, q8_0, f8_e4m3, q4_1, q4_0)
2. Disk KV cache persistence (/slots/0?action=save & restore): exact bytes, save_ms, restore_ms
3. 4 latest 100-char system prompts (A/B/C/D) x 10 simple questions under:
   - nocache_f16 (control: --no-cache-prompt --cache-ram 0 + action=erase before every request)
   - cache_f16, cache_q8_0, cache_f8_e4m3, cache_q4_1, cache_q4_0
4. Long-prompt scaling probe (~256 tok & ~512 tok) for storage and prefill speedup break-even.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

LLAMA_BIN = "/home/phsw/src/llama.cpp/build/bin/llama-server"
MODEL_PATH = "/home/phsw/models/Qwen3-0.6B-Q4_K_M.gguf"

LONG_PROMPT_256 = (
    "你的名字是小树莓，运行在树莓派 4B 本地，是一个面向嵌入式系统课程设计的端云协同语音与文字助手。"
    "你需要遵循以下交互规范：\n"
    "1. 回答尽量控制在 100 字以内，语气亲切、自然、带一点轻快的可爱感，但不要过度撒娇或堆砌表情。\n"
    "2. 听到用户的实验进展分享时，先接住具体的实验现象或成就，再给一句简短鼓励，不要把用户原话机械复述一遍。\n"
    "3. 听到硬件控制或操作指令时，只确认你听到的目标设备和动作意图；在没有真实传感器读数或执行回执前，严禁声称灯、风扇或窗户已经打开或关闭。\n"
    "4. 遇到你无法确定的状态、缺少日志的报错原因或超出本地知识范围的问题，明确说明无法确定，绝不编造已经完成的检查或虚假测量结果。\n"
    "5. 遇到明确要求输出格式的题目，优先严格遵守字数、标点和指定文字要求，不要附加额外解释。\n"
    "6. 当云端接口超时或断网时，你作为树莓派端侧兜底助手继续提供简洁可靠的回复，并提醒用户当前为本地模式。\n"
    "7. 回答基础知识与简单实验判断时，先给明确结论，再补一句最关键的理由，保持准确与诚实。"
)

LONG_PROMPT_512 = (
    LONG_PROMPT_256
    + "\n\n# 本地工具调用约定（实验扩展模拟）\n"
    "当且仅当用户明确询问实时时间、天气预报、设备温度或联网检索信息时，你可以输出如下 XML 工具调用标签，不要在普通闲聊中误触发：\n"
    "<tools>\n"
    '  {"name": "get_local_time", "description": "读取树莓派当前本地日期与北京时间", "parameters": {"type": "object", "properties": {"format": {"type": "string", "enum": ["iso", "cn"]}}, "required": []}}\n'
    '  {"name": "get_pi_health", "description": "读取树莓派 CPU 温度、供电限频掩码与可用内存", "parameters": {"type": "object", "properties": {}, "required": []}}\n'
    '  {"name": "get_weather", "description": "查询指定城市当前天气与温度", "parameters": {"type": "object", "properties": {"city": {"type": "string"}, "days": {"type": "integer", "minimum": 1, "maximum": 3}}, "required": ["city"]}}\n'
    '  {"name": "web_search", "description": "联网检索课程或技术文档摘要", "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "top_k": {"type": "integer", "default": 3}}, "required": ["query"]}}\n'
    "</tools>\n"
    "调用规则：\n"
    "- 若不需要调用工具，直接用自然中文回答用户，禁止输出 <tool_call> 标签。\n"
    "- 若需要调用工具，仅输出一个合法的 <tool_call>{\"name\": \"...\", \"arguments\": {...}}</tool_call> 块，等待系统返回 <tool_response> 后再整理最终回答。\n"
    "- 若参数缺失（例如问天气但未提供城市），应先简短追问缺失参数，而不是猜测默认城市。\n"
    "- 严禁执行任何关机、重启或删除系统文件的命令；安全关机必须由人类在终端手动执行 sudo shutdown -h now。"
)

CONDITIONS = [
    {"name": "nocache_f16", "ctk": "f16", "ctv": "f16", "fa": "on", "cache_prompt": False, "cache_ram": 0},
    {"name": "cache_f16", "ctk": "f16", "ctv": "f16", "fa": "on", "cache_prompt": True, "cache_ram": 256},
    {"name": "cache_q8_0", "ctk": "q8_0", "ctv": "q8_0", "fa": "on", "cache_prompt": True, "cache_ram": 256},
    {"name": "cache_f8_e4m3", "ctk": "f8_e4m3", "ctv": "f8_e4m3", "fa": "on", "cache_prompt": True, "cache_ram": 256},
    {"name": "cache_q4_1", "ctk": "q4_1", "ctv": "q4_1", "fa": "on", "cache_prompt": True, "cache_ram": 256},
    {"name": "cache_q4_0", "ctk": "q4_0", "ctv": "q4_0", "fa": "on", "cache_prompt": True, "cache_ram": 256},
]


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="microseconds")


def pi_state() -> dict:
    out = {}
    for cmd in ("get_throttled", "measure_temp"):
        try:
            out[cmd] = subprocess.check_output(["vcgencmd", cmd], text=True, stderr=subprocess.STDOUT, timeout=5).strip()
        except Exception as exc:
            out[cmd] = repr(exc)
    return out


def proc_mem_kb(pid: int) -> dict:
    info = {}
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            for key in ("VmRSS", "VmHWM", "VmSize"):
                if line.startswith(key + ":"):
                    parts = line.split()
                    info[key + "_kB"] = int(parts[1])
    except Exception as exc:
        info["error"] = repr(exc)
    return info


def sys_mem_kb() -> dict:
    info = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            for key in ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree"):
                if line.startswith(key + ":"):
                    info[key + "_kB"] = int(line.split()[1])
    except Exception as exc:
        info["error"] = repr(exc)
    return info


def http_post(url: str, body: dict, timeout: int = 120) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def wait_health(base_url: str, proc: subprocess.Popen, timeout_s: int = 45) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with opener.open(base_url + "/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


def append_jsonl(path: Path, row: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def render_system_prefix(system_text: str) -> str:
    return f"<|im_start|>system\n{system_text}<|im_end|>\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Pi KV cache reuse and precision experiment.")
    parser.add_argument("--prompts", type=Path, required=True)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8082)
    parser.add_argument("--ctx", type=int, default=2048)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--max-tokens", type=int, default=160)
    parser.add_argument("--suffix", type=str, default=" /no_think")
    parser.add_argument("--conditions", nargs="+", default=[c["name"] for c in CONDITIONS])
    args = parser.parse_args()

    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    slot_dir = out_dir / "slot_cache"
    slot_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = out_dir / "server_logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    prompts_obj = json.loads(args.prompts.read_text(encoding="utf-8-sig"))
    candidates = prompts_obj["candidates"]
    questions = [
        json.loads(line)
        for line in args.questions.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]

    records_path = out_dir / "records.jsonl"
    storage_path = out_dir / "storage_metrics.jsonl"
    scale_path = out_dir / "long_prompt_probe.jsonl"
    for p in (records_path, storage_path, scale_path):
        if p.exists():
            p.unlink()

    llama_ver = subprocess.check_output([LLAMA_BIN, "--version"], text=True, stderr=subprocess.STDOUT).strip()
    manifest = {
        "created_at": now_iso(),
        "hostname": os.uname().nodename,
        "uname": list(os.uname()),
        "llama_bin": LLAMA_BIN,
        "llama_version": llama_ver,
        "model_path": MODEL_PATH,
        "model_size_bytes": Path(MODEL_PATH).stat().st_size,
        "model_sha256": hashlib.file_digest(open(MODEL_PATH, "rb"), "sha256").hexdigest(),
        "prompts_sha256": hashlib.sha256(args.prompts.read_bytes()).hexdigest(),
        "questions_sha256": hashlib.sha256(args.questions.read_bytes()).hexdigest(),
        "port": args.port,
        "ctx": args.ctx,
        "threads": args.threads,
        "parallel_slots": 1,
        "temperature": 0,
        "seed": 42,
        "max_tokens_safety_cap": args.max_tokens,
        "suffix": args.suffix,
        "conditions": [c for c in CONDITIONS if c["name"] in args.conditions],
        "initial_pi_state": pi_state(),
        "initial_sys_mem": sys_mem_kb(),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    base_url = f"http://127.0.0.1:{args.port}"
    selected = [c for c in CONDITIONS if c["name"] in args.conditions]

    for cond in selected:
        cname = cond["name"]
        print(f"=== START CONDITION: {cname} ({now_iso()}) ===", flush=True)
        cmd = [
            LLAMA_BIN,
            "-m", MODEL_PATH,
            "--host", "127.0.0.1",
            "--port", str(args.port),
            "-c", str(args.ctx),
            "--threads", str(args.threads),
            "-np", "1",
            "-fa", cond["fa"],
            "-ctk", cond["ctk"],
            "-ctv", cond["ctv"],
            "--cache-ram", str(cond["cache_ram"]),
            "--slot-save-path", str(slot_dir),
        ]
        cmd.append("--cache-prompt" if cond["cache_prompt"] else "--no-cache-prompt")

        log_file = (logs_dir / f"{cname}.log").open("w", encoding="utf-8")
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT)
        try:
            if not wait_health(base_url, proc):
                raise RuntimeError(f"llama-server failed to start for {cname}, rc={proc.poll()}")

            mem_idle = proc_mem_kb(proc.pid)
            state_start = pi_state()
            print(f"  [{cname}] ready, idle mem={mem_idle}, state={state_start}", flush=True)

            # Warmup & disk save/restore measurement per system prompt (A/B/C/D)
            for cand in candidates:
                vid = cand["id"]
                sys_text = cand["system"]
                fname = f"sys_{vid}_{cname}.bin"

                if cond["cache_prompt"]:
                    http_post(f"{base_url}/slots/0?action=erase", {})
                    t0 = time.monotonic()
                    _, w_resp = http_post(
                        f"{base_url}/completion",
                        {
                            "prompt": render_system_prefix(sys_text),
                            "n_predict": 0,
                            "cache_prompt": True,
                            "id_slot": 0,
                        },
                    )
                    warmup_wall_s = time.monotonic() - t0
                    _, save_resp = http_post(f"{base_url}/slots/0?action=save", {"filename": fname})
                    disk_bytes = (slot_dir / fname).stat().st_size
                    http_post(f"{base_url}/slots/0?action=erase", {})
                    _, restore_resp = http_post(f"{base_url}/slots/0?action=restore", {"filename": fname})

                    append_jsonl(
                        storage_path,
                        {
                            "condition": cname,
                            "ctk": cond["ctk"],
                            "ctv": cond["ctv"],
                            "prompt_id": vid,
                            "prompt_chars": len(sys_text),
                            "tokens_evaluated": w_resp.get("tokens_evaluated"),
                            "warmup_timings": w_resp.get("timings"),
                            "warmup_wall_s": round(warmup_wall_s, 4),
                            "save_resp": save_resp,
                            "disk_bytes": disk_bytes,
                            "restore_resp": restore_resp,
                            "proc_mem_kb": proc_mem_kb(proc.pid),
                            "ts": now_iso(),
                        },
                    )
                    print(
                        f"  [{cname}][{vid}] tok={w_resp.get('tokens_evaluated')} disk={disk_bytes}B "
                        f"save={save_resp.get('timings',{}).get('save_ms')}ms "
                        f"restore={restore_resp.get('timings',{}).get('restore_ms')}ms",
                        flush=True,
                    )

                for q_idx, q in enumerate(questions):
                    qid = q["id"]
                    qtext = q["question"]
                    reuse_mode = "nocache"
                    if not cond["cache_prompt"]:
                        http_post(f"{base_url}/slots/0?action=erase", {})
                    else:
                        reuse_mode = "disk_restored" if q_idx == 0 else "ram_cached"

                    req_body = {
                        "messages": [
                            {"role": "system", "content": sys_text},
                            {"role": "user", "content": qtext + args.suffix},
                        ],
                        "temperature": 0,
                        "seed": 42,
                        "max_tokens": args.max_tokens,
                        "cache_prompt": cond["cache_prompt"],
                        "id_slot": 0,
                    }
                    t0 = time.monotonic()
                    status = None
                    err = None
                    answer = ""
                    finish = None
                    usage = None
                    timings = None
                    try:
                        status, resp = http_post(f"{base_url}/v1/chat/completions", req_body, timeout=120)
                        choice = resp["choices"][0]
                        answer = choice["message"].get("content") or ""
                        finish = choice.get("finish_reason")
                        usage = resp.get("usage")
                        timings = resp.get("timings")
                    except Exception as exc:
                        err = repr(exc)
                    elapsed = time.monotonic() - t0

                    append_jsonl(
                        records_path,
                        {
                            "condition": cname,
                            "ctk": cond["ctk"],
                            "ctv": cond["ctv"],
                            "cache_prompt": cond["cache_prompt"],
                            "reuse_mode": reuse_mode,
                            "prompt_id": vid,
                            "question_id": qid,
                            "scenario": q.get("scenario", ""),
                            "question": qtext,
                            "http_status": status,
                            "finish_reason": finish,
                            "answer": answer,
                            "usage": usage,
                            "timings": timings,
                            "wall_seconds": round(elapsed, 4),
                            "error": err,
                            "ts": now_iso(),
                        },
                    )
                print(f"  [{cname}][{vid}] finished {len(questions)} questions", flush=True)

            # Long-prompt scaling probe (256-tok & 512-tok)
            for pname, ptext in (("LONG_256", LONG_PROMPT_256), ("LONG_512", LONG_PROMPT_512)):
                probe_user = "我第一次让传感器读出了温度，陪我高兴一句！" + args.suffix
                if not cond["cache_prompt"]:
                    http_post(f"{base_url}/slots/0?action=erase", {})
                    t0 = time.monotonic()
                    _, r_cold = http_post(
                        f"{base_url}/v1/chat/completions",
                        {
                            "messages": [
                                {"role": "system", "content": ptext},
                                {"role": "user", "content": probe_user},
                            ],
                            "temperature": 0,
                            "seed": 42,
                            "max_tokens": args.max_tokens,
                            "cache_prompt": False,
                            "id_slot": 0,
                        },
                    )
                    cold_wall = time.monotonic() - t0
                    append_jsonl(
                        scale_path,
                        {
                            "condition": cname,
                            "probe_id": pname,
                            "prompt_chars": len(ptext),
                            "cold_usage": r_cold.get("usage"),
                            "cold_timings": r_cold.get("timings"),
                            "cold_wall_s": round(cold_wall, 4),
                            "cold_answer": r_cold["choices"][0]["message"].get("content", ""),
                            "proc_mem_kb": proc_mem_kb(proc.pid),
                            "ts": now_iso(),
                        },
                    )
                else:
                    http_post(f"{base_url}/slots/0?action=erase", {})
                    _, w_resp = http_post(
                        f"{base_url}/completion",
                        {
                            "prompt": render_system_prefix(ptext),
                            "n_predict": 0,
                            "cache_prompt": True,
                            "id_slot": 0,
                        },
                    )
                    pfname = f"probe_{pname}_{cname}.bin"
                    _, save_resp = http_post(f"{base_url}/slots/0?action=save", {"filename": pfname})
                    disk_bytes = (slot_dir / pfname).stat().st_size
                    http_post(f"{base_url}/slots/0?action=erase", {})
                    _, restore_resp = http_post(f"{base_url}/slots/0?action=restore", {"filename": pfname})
                    t0 = time.monotonic()
                    _, r_hit = http_post(
                        f"{base_url}/v1/chat/completions",
                        {
                            "messages": [
                                {"role": "system", "content": ptext},
                                {"role": "user", "content": probe_user},
                            ],
                            "temperature": 0,
                            "seed": 42,
                            "max_tokens": args.max_tokens,
                            "cache_prompt": True,
                            "id_slot": 0,
                        },
                    )
                    hit_wall = time.monotonic() - t0
                    append_jsonl(
                        scale_path,
                        {
                            "condition": cname,
                            "probe_id": pname,
                            "prompt_chars": len(ptext),
                            "prefix_tokens": w_resp.get("tokens_evaluated"),
                            "prefix_warmup_timings": w_resp.get("timings"),
                            "save_resp": save_resp,
                            "disk_bytes": disk_bytes,
                            "restore_resp": restore_resp,
                            "hit_usage": r_hit.get("usage"),
                            "hit_timings": r_hit.get("timings"),
                            "hit_wall_s": round(hit_wall, 4),
                            "hit_answer": r_hit["choices"][0]["message"].get("content", ""),
                            "proc_mem_kb": proc_mem_kb(proc.pid),
                            "ts": now_iso(),
                        },
                    )

            mem_after = proc_mem_kb(proc.pid)
            state_end = pi_state()
            append_jsonl(
                storage_path,
                {
                    "condition": cname,
                    "event": "condition_summary",
                    "ctk": cond["ctk"],
                    "ctv": cond["ctv"],
                    "mem_idle_kb": mem_idle,
                    "mem_after_kb": mem_after,
                    "state_start": state_start,
                    "state_end": state_end,
                    "ts": now_iso(),
                },
            )
            print(f"=== DONE CONDITION: {cname} mem_after={mem_after} state={state_end} ===", flush=True)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
            log_file.close()

    # Clean up binary slot cache files after metrics are recorded so SD card stays tidy
    for bin_file in slot_dir.glob("*.bin"):
        bin_file.unlink()
    print("ALL_DONE", now_iso(), pi_state(), flush=True)


if __name__ == "__main__":
    main()
