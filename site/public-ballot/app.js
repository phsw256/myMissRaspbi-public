(() => {
  "use strict";

  const STORAGE_KEY = "mymissraspbi_public_ballot_v2";
  const CFG = window.BALLOT_CONFIG || {};

  // Wire values stay "left" / "right" for full backward compatibility with Worker & PC decoder;
  // UI displays slot labels "回答 A" / "回答 B" so both desktop (side-by-side) and mobile portrait (top-bottom) read naturally.
  const FIT_OPTIONS = [
    { value: "left", label: "回答 A 更符合" },
    { value: "right", label: "回答 B 更符合" },
    { value: "both", label: "两个都符合" },
    { value: "neither", label: "两个都不符合" },
  ];

  const PREF_OPTIONS = [
    { value: "left", label: "更喜欢回答 A" },
    { value: "right", label: "更喜欢回答 B" },
    { value: "both", label: "两个都喜欢" },
    { value: "neither", label: "两个都不喜欢" },
  ];

  const $ = (id) => document.getElementById(id);

  let pool = null;
  let poolById = new Map();
  let state = null;
  let currentPos = 0;

  // Auto-sync state
  let autoSyncTimer = null;
  let syncInFlight = false;
  let syncQueued = false;
  let syncStatus = { state: "idle", text: "选完自动同步" };

  function randomId(prefix) {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return `${prefix}_${window.crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`;
    }
    return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  }

  function shuffle(arr) {
    const out = arr.slice();
    for (let i = out.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [out[i], out[j]] = [out[j], out[i]];
    }
    return out;
  }

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) return JSON.parse(raw);
    } catch (_) {
      // ignore corrupted local storage
    }
    return null;
  }

  function saveState() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (_) {
      showBanner("warn", "浏览器本地存储已满或被禁用，建议点击「导出 JSON」留存你的评票。");
    }
  }

  function ensureState(loadedPool) {
    const validIds = loadedPool.items.map((x) => x.pair_id);
    const validSet = new Set(validIds);
    let saved = loadState();
    if (!saved || typeof saved !== "object" || !saved.participant_id) {
      saved = {
        participant_id: randomId("anon"),
        nickname: "",
        order: shuffle(validIds),
        seen_count: 1,
        flips: {},
        votes: {},
        last_submission: null,
        last_synced_digest: "",
      };
    } else {
      const keptOrder = (Array.isArray(saved.order) ? saved.order : []).filter((id) => validSet.has(id));
      const missing = validIds.filter((id) => !keptOrder.includes(id));
      saved.order = keptOrder.concat(shuffle(missing));
      saved.flips = saved.flips && typeof saved.flips === "object" ? saved.flips : {};
      saved.votes = saved.votes && typeof saved.votes === "object" ? saved.votes : {};
      saved.seen_count = Math.max(1, Math.min(saved.order.length, Number(saved.seen_count) || 1));
      saved.last_synced_digest = typeof saved.last_synced_digest === "string" ? saved.last_synced_digest : "";
    }
    for (const pid of validIds) {
      if (typeof saved.flips[pid] !== "boolean") {
        saved.flips[pid] = Math.random() < 0.5;
      }
    }
    state = saved;
    currentPos = Math.min(state.seen_count - 1, state.order.length - 1);
    saveState();
  }

  function isVoted(v) {
    return Boolean(v && (v.fit || v.preference));
  }

  function votedEntries() {
    const list = [];
    for (const pid of state.order) {
      const v = state.votes[pid];
      if (!isVoted(v)) continue;
      const item = poolById.get(pid);
      if (!item) continue;
      const flipped = Boolean(state.flips[pid]);
      const leftId = flipped ? "cand_2" : "cand_1";
      const rightId = flipped ? "cand_1" : "cand_2";
      const mapChoiceToCandidate = (choice) => {
        if (choice === "left") return leftId;
        if (choice === "right") return rightId;
        return null;
      };
      list.push({
        pair_id: pid,
        batch_id: item.batch_id,
        question_id: item.question_id,
        content_sha256: item.content_sha256,
        fit: v.fit || null,
        preference: v.preference || null,
        note: (v.note || "").trim(),
        updated_at: v.updated_at || new Date().toISOString(),
        presentation: {
          schema: "public-ballot-random-sides-v1",
          flipped,
          displayed_left_id: leftId,
          displayed_right_id: rightId,
          selected_fit_candidate_id: mapChoiceToCandidate(v.fit),
          selected_preference_candidate_id: mapChoiceToCandidate(v.preference),
          note_reference: "displayed-slot-A-B",
        },
      });
    }
    return list;
  }

  function computeContentDigest() {
    const votes = votedEntries().map((v) => [v.pair_id, v.fit, v.preference, v.note]);
    return JSON.stringify({ n: (state.nickname || "").trim().slice(0, 32), v: votes });
  }

  function hasUnsyncedChanges() {
    const count = votedEntries().length;
    if (count === 0) return false;
    return computeContentDigest() !== (state.last_synced_digest || "");
  }

  function buildSubmissionPayload() {
    const votes = votedEntries();
    return {
      schema_version: "public-ballot-submission-v1",
      submission_id: randomId("sub"),
      submitted_at: new Date().toISOString(),
      site_version: CFG.siteVersion || "public-ballot-v2.1",
      pool_schema: pool.schema_version,
      participant_id: state.participant_id,
      nickname: (state.nickname || "").trim().slice(0, 32),
      vote_count: votes.length,
      votes,
    };
  }

  function showBanner(tone, text) {
    const el = $("banner");
    el.dataset.tone = tone;
    el.textContent = text;
    el.hidden = false;
  }

  function setSyncStatus(stateName, text) {
    syncStatus = { state: stateName, text };
    const badge = $("sync-badge");
    if (badge) {
      badge.dataset.state = stateName;
      badge.textContent = text;
    }
    const dockSync = $("dock-sync");
    if (dockSync) {
      dockSync.dataset.state = stateName;
      dockSync.textContent = text;
    }
  }

  function renderChoiceGroup(containerId, name, options, selectedValue, onSelect) {
    const box = $(containerId);
    box.innerHTML = "";
    for (const opt of options) {
      const label = document.createElement("label");
      label.className = "choice-pill";
      label.dataset.choice = opt.value;
      const input = document.createElement("input");
      input.type = "radio";
      input.name = name;
      input.value = opt.value;
      input.checked = selectedValue === opt.value;
      input.addEventListener("change", () => onSelect(opt.value));
      const span = document.createElement("span");
      span.textContent = opt.label;
      label.append(input, span);
      box.append(label);
    }
  }

  function renderStatus() {
    const total = pool.items.length;
    const count = votedEntries().length;
    $("progress-text").textContent = `已评 ${count} / ${total} 题`;
    const pct = total ? Math.round((count / total) * 100) : 0;
    $("progress-fill").style.width = `${pct}%`;
    $("progress-bar").setAttribute("aria-valuemax", String(total));
    $("progress-bar").setAttribute("aria-valuenow", String(count));

    const dockProg = $("dock-progress");
    if (dockProg) dockProg.textContent = `已评 ${count}/${total}`;

    $("submit-btn").disabled = count === 0 || syncInFlight;
    $("export-btn").disabled = count === 0;
    $("copy-btn").disabled = count === 0;
    $("submit-btn").textContent = CFG.collectorSubmitUrl
      ? (syncInFlight ? "正在同步…" : `立即同步（${count} 题）`)
      : `导出评票（${count} 题）`;

    if (syncStatus.state === "idle") {
      if (count === 0) {
        setSyncStatus("idle", CFG.collectorSubmitUrl ? "选完自动同步" : "离线模式（可导出）");
      } else if (!hasUnsyncedChanges() && state.last_submission) {
        setSyncStatus("ok", `✓ 已自动同步 ${count} 题`);
      } else {
        setSyncStatus("idle", CFG.collectorSubmitUrl ? `待同步 ${count} 题` : `已暂存本机 ${count} 题`);
      }
    }
  }

  function renderHistory() {
    const strip = $("history-strip");
    strip.innerHTML = "";
    for (let i = 0; i < state.seen_count; i++) {
      const pid = state.order[i];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "hist-btn";
      btn.textContent = String(i + 1);
      btn.title = `查看第 ${i + 1} 题`;
      btn.dataset.voted = isVoted(state.votes[pid]) ? "true" : "false";
      if (i === currentPos) btn.setAttribute("aria-current", "step");
      btn.addEventListener("click", () => {
        flushAutoSyncNow();
        currentPos = i;
        renderCurrent();
      });
      strip.append(btn);
    }
  }

  function updateCardHighlight(vote) {
    const leftPicked = vote && (vote.fit === "left" || vote.preference === "left");
    const rightPicked = vote && (vote.fit === "right" || vote.preference === "right");
    $("card-left").classList.toggle("is-picked", Boolean(leftPicked));
    $("card-right").classList.toggle("is-picked", Boolean(rightPicked));
  }

  function renderCurrent() {
    const pid = state.order[currentPos];
    const item = poolById.get(pid);
    if (!item) return;

    const flipped = Boolean(state.flips[pid]);
    const leftText = flipped ? item.cand_2 : item.cand_1;
    const rightText = flipped ? item.cand_1 : item.cand_2;
    const vote = state.votes[pid] || { fit: null, preference: null, note: "" };

    $("q-scenario").textContent = item.scenario || "未分类";
    $("q-source").textContent = item.source_label;
    $("q-index").textContent = `第 ${currentPos + 1} / ${state.order.length} 题`;
    $("question-text").textContent = item.question;
    $("answer-left").textContent = leftText;
    $("answer-right").textContent = rightText;

    const patchVote = (patch) => {
      const prev = state.votes[pid] || { fit: null, preference: null, note: "" };
      state.votes[pid] = { ...prev, ...patch, updated_at: new Date().toISOString() };
      saveState();
      updateCardHighlight(state.votes[pid]);
      $("clear-fit").hidden = !state.votes[pid].fit;
      $("clear-pref").hidden = !state.votes[pid].preference;
      renderStatus();
      renderHistory();
      scheduleAutoSync(1500);
    };

    renderChoiceGroup("fit-choices", "fit", FIT_OPTIONS, vote.fit, (val) => patchVote({ fit: val }));
    renderChoiceGroup("pref-choices", "pref", PREF_OPTIONS, vote.preference, (val) => patchVote({ preference: val }));

    $("clear-fit").hidden = !vote.fit;
    $("clear-pref").hidden = !vote.preference;
    $("clear-fit").onclick = () => {
      patchVote({ fit: null });
      renderCurrent();
    };
    $("clear-pref").onclick = () => {
      patchVote({ preference: null });
      renderCurrent();
    };

    const noteEl = $("vote-note");
    noteEl.value = vote.note || "";
    noteEl.oninput = () => {
      const prev = state.votes[pid] || { fit: null, preference: null, note: "" };
      state.votes[pid] = { ...prev, note: noteEl.value, updated_at: new Date().toISOString() };
      saveState();
      if (isVoted(state.votes[pid])) {
        scheduleAutoSync(2200);
      }
    };
    noteEl.onblur = () => {
      if (hasUnsyncedChanges()) {
        flushAutoSyncNow();
      }
    };

    const atFirst = currentPos === 0;
    const isLastUnseen = currentPos >= state.order.length - 1;
    const nextLabel = isLastUnseen
      ? "已是最后一题"
      : currentPos + 1 < state.seen_count
        ? "下一题 →"
        : "随机下一题 →";

    $("prev-btn").disabled = atFirst;
    $("next-btn").disabled = isLastUnseen;
    $("next-btn").textContent = nextLabel;

    const dockPrev = $("dock-prev-btn");
    const dockNext = $("dock-next-btn");
    if (dockPrev) dockPrev.disabled = atFirst;
    if (dockNext) {
      dockNext.disabled = isLastUnseen;
      dockNext.textContent = isLastUnseen ? "已到末题" : "下一题 →";
    }

    updateCardHighlight(vote);
    renderStatus();
    renderHistory();
  }

  function downloadJson(payload) {
    const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `mymissraspbi-ballot-${payload.submission_id}.json`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function scheduleAutoSync(delayMs = 1500) {
    if (!CFG.collectorSubmitUrl) return;
    if (!hasUnsyncedChanges()) return;
    if (autoSyncTimer) clearTimeout(autoSyncTimer);
    setSyncStatus("syncing", "正在自动保存…");
    autoSyncTimer = setTimeout(() => {
      autoSyncTimer = null;
      submitOnline({ silent: true });
    }, delayMs);
  }

  function flushAutoSyncNow(useKeepalive = false) {
    if (!CFG.collectorSubmitUrl) return;
    if (autoSyncTimer) {
      clearTimeout(autoSyncTimer);
      autoSyncTimer = null;
    }
    if (!hasUnsyncedChanges()) return;
    submitOnline({ silent: true, keepalive: useKeepalive });
  }

  async function submitOnline(opts = {}) {
    const silent = Boolean(opts.silent);
    const keepalive = Boolean(opts.keepalive);
    const payload = buildSubmissionPayload();
    if (!payload.vote_count) return;

    if (!CFG.collectorSubmitUrl) {
      if (!silent) {
        downloadJson(payload);
        showBanner("warn", `当前页面尚未绑定在线收集端点，已为你直接导出评票文件（${payload.vote_count} 题）。${CFG.contactHint || ""}`);
      }
      return;
    }

    if (syncInFlight) {
      syncQueued = true;
      return;
    }

    const digestAtSend = computeContentDigest();
    syncInFlight = true;
    setSyncStatus("syncing", "正在同步…");
    renderStatus();

    try {
      const controller = new AbortController();
      const timer = keepalive ? null : setTimeout(() => controller.abort(), 15000);
      const res = await fetch(CFG.collectorSubmitUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        keepalive,
        signal: keepalive ? undefined : controller.signal,
      });
      if (timer) clearTimeout(timer);
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.error || `HTTP ${res.status}`);
      }
      state.last_submission = {
        submission_id: body.submission_id || payload.submission_id,
        vote_count: payload.vote_count,
        submitted_at: payload.submitted_at,
      };
      state.last_synced_digest = digestAtSend;
      saveState();
      setSyncStatus("ok", `✓ 已自动同步 ${payload.vote_count} 题`);
      if (!silent) {
        showBanner(
          "ok",
          `同步成功！已收妥你的 ${payload.vote_count} 题盲评（回执号：${state.last_submission.submission_id}）。继续作答会自动更新，随时离开也不会丢票。`
        );
      }
    } catch (err) {
      setSyncStatus("error", "同步失败（已存本机）");
      if (!silent) {
        showBanner(
          "error",
          `在线同步失败（${err.message}）。你的 ${payload.vote_count} 题进度完好保存在本机，可稍后重试，或点「导出 JSON / 复制评票」保底留存。`
        );
      }
    } finally {
      syncInFlight = false;
      renderStatus();
      if (syncQueued) {
        syncQueued = false;
        if (hasUnsyncedChanges()) {
          scheduleAutoSync(600);
        }
      }
    }
  }

  function goPrev() {
    if (currentPos > 0) {
      flushAutoSyncNow();
      currentPos -= 1;
      renderCurrent();
      scrollToStageTop();
    }
  }

  function goNext() {
    if (currentPos < state.order.length - 1) {
      flushAutoSyncNow();
      currentPos += 1;
      if (currentPos + 1 > state.seen_count) {
        state.seen_count = currentPos + 1;
        saveState();
      }
      renderCurrent();
      scrollToStageTop();
    }
  }

  function scrollToStageTop() {
    const stage = $("ballot-stage");
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    if (rect.top < 0 || window.innerWidth <= 720) {
      stage.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  async function init() {
    $("collector-mode-hint").textContent = CFG.collectorSubmitUrl
      ? `已开启每题自动云端同步 · 版本 ${CFG.siteVersion || "v2.1"}`
      : `当前为纯离线静态模式（提交将自动导出 JSON）`;

    try {
      const res = await fetch("./data/public-pool.json", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      pool = await res.json();
      poolById = new Map(pool.items.map((x) => [x.pair_id, x]));
    } catch (err) {
      $("pool-badge").textContent = "题池加载失败";
      showBanner("error", `无法加载公开题池（${err.message}）。如在本地双击打开 HTML，请使用 HTTP 服务器预览。`);
      return;
    }

    $("pool-badge").textContent = `已收录 ${pool.total_pairs} 道树莓派真机实测题`;
    ensureState(pool);

    const nickEl = $("nickname");
    nickEl.value = state.nickname || "";
    nickEl.addEventListener("input", () => {
      state.nickname = nickEl.value.slice(0, 32);
      saveState();
      if (votedEntries().length > 0) {
        scheduleAutoSync(2000);
      }
    });
    nickEl.addEventListener("blur", () => {
      if (hasUnsyncedChanges()) flushAutoSyncNow();
    });

    $("prev-btn").addEventListener("click", goPrev);
    $("next-btn").addEventListener("click", goNext);
    const dockPrev = $("dock-prev-btn");
    const dockNext = $("dock-next-btn");
    if (dockPrev) dockPrev.addEventListener("click", goPrev);
    if (dockNext) dockNext.addEventListener("click", goNext);

    $("submit-btn").addEventListener("click", () => submitOnline({ silent: false }));

    $("export-btn").addEventListener("click", () => {
      const payload = buildSubmissionPayload();
      if (!payload.vote_count) return;
      downloadJson(payload);
      showBanner("ok", `已导出 ${payload.vote_count} 题评票 JSON（回执号：${payload.submission_id}）。`);
    });

    $("copy-btn").addEventListener("click", async () => {
      const payload = buildSubmissionPayload();
      if (!payload.vote_count) return;
      try {
        await navigator.clipboard.writeText(JSON.stringify(payload));
        showBanner("ok", `已复制 ${payload.vote_count} 题评票文本到剪贴板，可直接粘贴发送。`);
      } catch (_) {
        showBanner("warn", "浏览器未授予剪贴板权限，请改用「导出 JSON」。");
      }
    });

    $("reset-btn").addEventListener("click", () => {
      if (!window.confirm("确定清空此浏览器中暂存的本地进度并重新随机抽题吗？（已同步到云端的票不会被删除）")) {
        return;
      }
      localStorage.removeItem(STORAGE_KEY);
      ensureState(pool);
      $("nickname").value = "";
      setSyncStatus("idle", "选完自动同步");
      showBanner("warn", "已重置本机浏览器进度。");
      renderCurrent();
    });

    // Best-effort keepalive flush when a classmate closes the tab or switches apps mid-way
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") {
        flushAutoSyncNow(true);
      }
    });
    window.addEventListener("pagehide", () => {
      flushAutoSyncNow(true);
    });

    renderCurrent();
  }

  init();
})();
