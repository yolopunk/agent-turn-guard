"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const actions = {
    notify: { label: "发送提醒", icon: "◷", description: "在会话中显示你的提醒，不额外启动模型请求。" },
    checkpoint: { label: "保存进度摘要", icon: "▤", description: "请当前会话整理交接摘要，并保存到本机，便于稍后继续。" },
    handoff: { label: "新会话摘要续接", icon: "↗", description: "生成交接摘要，新建会话并带上目标、约束与未完成事项，继续当前工作。" },
    compact: { label: "压缩当前上下文", icon: "⇥", description: "在当前会话完成回复后，通过 Codex 控制接口压缩上下文。接口不可用时会记录执行结果。" },
    prompt: { label: "执行自定义提示", icon: "✳", description: "达到轮次后，将这里的提示交给当前会话继续执行。" },
  };
  const stateLabels = {
    queued: "等待触发", awaiting_summary: "等待摘要", awaiting_prompt: "等待提示执行", pending: "等待执行", running: "执行中", submitting: "正在提交", submitted: "已提交",
    succeeded: "已完成", completed: "已完成", failed: "执行失败", error: "执行失败", unknown: "结果待确认", cancelled: "已取消",
    notified: "已提醒", checkpoint: "已保存摘要", checkpoint_only: "摘要已保存", prompt_reported: "提示已执行", handoff_reported: "已发起续接", handed_off: "已续接", blocked: "等待处理", skipped: "已跳过",
  };
  let snapshot = null;
  let draft = null;
  let savedJson = "";
  let saving = false;
  let loading = false;
  let editingIndex = null;
  let connected = false;
  let selectedSessionKey = null;
  let hostOrigin = null;
  let requestId = 0;
  let toastTimer;
  let confirmationResolve;
  const pending = new Map();
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const dirty = () => draft !== null && JSON.stringify(draft) !== savedJson;

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  }

  function send(message) {
    window.parent.postMessage({ jsonrpc: "2.0", ...message }, hostOrigin || "*");
  }

  function rpc(method, params, timeout = 15000) {
    return new Promise((resolve, reject) => {
      const id = ++requestId;
      const timer = window.setTimeout(() => {
        pending.delete(id);
        reject(new Error("插件连接超时，请重新打开设置面板后重试。"));
      }, timeout);
      pending.set(id, { resolve, reject, timer });
      send({ id, method, params });
    });
  }

  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || !event.data || event.data.jsonrpc !== "2.0") return;
    if (hostOrigin && event.origin !== hostOrigin) return;
    const message = event.data;
    if (message.id !== undefined && pending.has(message.id)) {
      if (event.origin && event.origin !== "null") hostOrigin = event.origin;
      const item = pending.get(message.id);
      window.clearTimeout(item.timer);
      pending.delete(message.id);
      if (message.error) item.reject(new Error(message.error.message || "插件未能完成此操作。"));
      else item.resolve(message.result);
    } else if (message.method === "ui/notifications/tool-result") {
      const value = unwrap(message.params);
      if (value && value.config && value.revision && !dirty() && !saving && !loading) applyState(value);
    } else if (message.method === "ui/notifications/host-context-changed") {
      announceSize();
    }
  });

  function unwrap(result) {
    if (!result || typeof result !== "object") return null;
    if (result.structuredContent && typeof result.structuredContent === "object") return result.structuredContent;
    if (result.config) return result;
    const text = Array.isArray(result.content) && result.content.find((part) => part.type === "text" && typeof part.text === "string");
    if (text) {
      try { return JSON.parse(text.text); } catch { return null; }
    }
    return null;
  }

  async function callTool(name, args) {
    const result = await rpc("tools/call", { name, arguments: args }, 30000);
    const value = unwrap(result);
    if (result && result.isError || value && value.error) {
      const error = new Error(value && value.error || "插件未能完成此操作，请重试。");
      error.code = value && value.code;
      throw error;
    }
    if (!value || !value.config || typeof value.revision !== "string") throw new Error("插件返回的配置不完整，请重新打开设置面板。");
    return value;
  }

  function banner(message, type = "info", reload = false) {
    const box = $("connection-banner");
    box.className = `notice notice-${type}`;
    box.replaceChildren(element("span", "", message));
    if (reload) {
      const button = element("button", "", "重新载入配置");
      button.type = "button";
      button.addEventListener("click", () => refresh(true));
      box.append(button);
    }
    box.hidden = false;
  }

  function toast(message) {
    window.clearTimeout(toastTimer);
    $("toast").textContent = message;
    $("toast").hidden = false;
    toastTimer = window.setTimeout(() => { $("toast").hidden = true; }, 3200);
  }

  function applyState(value) {
    snapshot = value;
    draft = clone(value.config);
    savedJson = JSON.stringify(draft);
    connected = true;
    $("version").textContent = value.version || "0.6.3";
    $("config-path").textContent = value.configPath || "未提供";
    $("data-path").textContent = value.status && value.status.dataDir || value.config.dataDir || "使用 Codex 默认数据目录";
    $("codex-command").textContent = Array.isArray(value.config.codexCommand) ? value.config.codexCommand.join(" ") : "codex";
    renderActivity();
    renderRules();
    updateControls();
  }

  function renderRules() {
    const list = $("rules-list");
    list.replaceChildren();
    const rules = draft.rules || [];
    if (!rules.length) {
      const empty = element("div", "empty-state");
      empty.append(element("span", "empty-symbol", "＋"), element("h3", "", "为下一段会话安排一步"), element("p", "", "新增一条规则，或从下方选择常用设置。"));
      list.append(empty);
    }
    rules.forEach((rule, index) => {
      const definition = actions[rule.action] || { label: rule.action, icon: "↗", description: "" };
      const card = element("article", `rule-card${rule.enabled === false ? " is-disabled" : ""}`);
      card.dataset.ruleId = rule.id;
      const icon = element("span", "rule-icon", definition.icon);
      icon.setAttribute("aria-hidden", "true");
      const info = element("div", "rule-info");
      const title = element("div", "rule-title-line");
      title.append(element("span", "rule-title", definition.label), element("span", "rule-id", rule.id));
      info.append(title, element("p", "rule-description", rule.action === "notify" && rule.message ? rule.message : definition.description));
      const timing = element("div", "rule-timing");
      const progress = ruleProgress(rule);
      const threshold = element("strong", "", progress.turn === null ? rule.threshold : progress.turn);
      threshold.append(element("span", "", "轮"));
      timing.append(threshold, element("small", "", progress.label));
      const controls = element("div", "rule-controls");
      const toggle = element("label", "rule-switch");
      const checkbox = element("input", "switch-input");
      checkbox.type = "checkbox";
      checkbox.checked = rule.enabled !== false;
      checkbox.setAttribute("role", "switch");
      checkbox.setAttribute("aria-label", `启用规则 ${rule.id}`);
      checkbox.disabled = saving;
      checkbox.addEventListener("change", () => { draft.rules[index].enabled = checkbox.checked; renderRules(); updateControls(); });
      const track = element("span", "switch-track");
      track.setAttribute("aria-hidden", "true");
      toggle.append(checkbox, track);
      const edit = element("button", "button button-quiet edit-button", "编辑");
      edit.type = "button";
      edit.disabled = saving;
      edit.setAttribute("aria-label", `编辑规则 ${rule.id}`);
      edit.addEventListener("click", () => openRule(index));
      const remove = element("button", "icon-button delete", "×");
      remove.type = "button";
      remove.disabled = saving;
      remove.setAttribute("aria-label", `删除规则 ${rule.id}`);
      remove.title = "删除规则";
      remove.addEventListener("click", async () => {
        if (await confirmAction("删除这条规则？", `规则「${rule.id}」会从当前草稿移除。保存配置后才会生效，你也可以撤销全部变更。`, "删除规则")) {
          draft.rules.splice(index, 1);
          renderRules(); updateControls(); toast("已从草稿移除规则，保存后生效。");
          $("add-rule").focus();
        }
      });
      controls.append(toggle, edit, remove);
      card.append(icon, info, timing, controls);
      list.append(card);
    });
    $("stat-rules").textContent = String(rules.filter((rule) => rule.enabled !== false).length);
  }

  function ruleProgress(rule) {
    const sessions = snapshot.status && Array.isArray(snapshot.status.sessions) ? snapshot.status.sessions : [];
    const session = sessions.find((item) => item.sessionKey === selectedSessionKey);
    if (!session) return { turn: null, label: `触发阈值 · ${rule.repeat === false ? "单次" : `每 ${rule.threshold} 轮`}` };

    const turns = Number(session.turns) || 0;
    const triggered = new Set(session.triggeredRuleIds || []);
    if (rule.repeat === false && triggered.has(rule.id)) return { turn: null, label: "已触发 · 单次规则" };
    if (rule.repeat === false && turns >= rule.threshold) {
      return { turn: rule.threshold, label: "已过触发点 · 不会补发" };
    }
    const nextTurn = rule.repeat === false
      ? rule.threshold
      : (Math.floor(turns / rule.threshold) + 1) * rule.threshold;
    const remaining = nextTurn - turns;
    const paused = draft.enabled === false || rule.enabled === false;
    const label = paused
      ? `规则已暂停 · 距阈值 ${remaining} 轮`
      : `还差 ${remaining} 轮 · ${rule.repeat === false ? "单次触发" : "下次触发"}`;
    return { turn: nextTurn, label };
  }

  function shortDate(value) {
    if (!value) return "";
    const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
  }

  function renderActivity() {
    const status = snapshot.status || {};
    const sessions = Array.isArray(status.sessions) ? status.sessions : [];
    const jobs = Array.isArray(status.jobs) ? status.jobs : [];
    const guard = status.modelTurnGuard || draft.modelTurnGuard || { enabled: false, threshold: 80 };
    const modelRequests = sessions.reduce((sum, session) => sum + (Number(session.modelRequests) || 0), 0);
    $("stat-sessions").textContent = String(sessions.length);
    $("stat-turns").textContent = String(sessions.reduce((sum, session) => sum + (Number(session.turns) || 0), 0));
    $("stat-model-requests").textContent = String(modelRequests);
    if (!sessions.some((session) => session.sessionKey === selectedSessionKey)) {
      selectedSessionKey = sessions[0] ? sessions[0].sessionKey : null;
    }
    const sessionSelect = $("progress-session");
    sessionSelect.replaceChildren();
    if (!sessions.length) {
      sessionSelect.append(element("option", "", "完成一轮后显示会话进度"));
      sessionSelect.value = "";
      sessionSelect.disabled = true;
      $("progress-turns").textContent = "—";
    } else {
      sessions.forEach((session, index) => {
        const name = session.cwd || session.session_id || "会话";
        const shortId = session.session_id ? ` · ${session.session_id.slice(0, 8)}` : "";
        const modelLabel = guard.enabled ? ` · 模型 ${session.modelRequests || 0}/${guard.threshold}` : "";
        const option = element("option", "", `${index === 0 ? "最近记录 · " : ""}${name}${shortId} · ${session.turns || 0} 轮${modelLabel}`);
        option.value = session.sessionKey;
        sessionSelect.append(option);
      });
      sessionSelect.value = selectedSessionKey;
      sessionSelect.disabled = loading || saving;
      const selected = sessions.find((session) => session.sessionKey === selectedSessionKey);
      $("progress-turns").textContent = guard.enabled
        ? `用户 ${selected.turns || 0} 轮 · 模型 ${selected.modelRequests || 0}/${guard.threshold}`
        : `第 ${selected.turns || 0} 轮`;
    }
    $("progress-session-hint").textContent = sessions.length
      ? "按所选的最近记录会话预览规则触发进度；这不一定是当前打开的聊天。"
      : "完成一轮后，这里会显示最近记录会话的规则进度。";
    $("model-guard-summary").textContent = guard.enabled
      ? `模型请求保护已开启：达到 ${guard.threshold} 次后生成交接摘要并新建会话。`
      : "模型请求保护未开启，仅统计用户轮次。";
    const sessionsList = $("sessions-list");
    sessionsList.replaceChildren();
    if (!sessions.length) sessionsList.append(element("div", "record-empty", "还没有记录。启用钩子后，完成一轮会话就会显示在这里。"));
    sessions.slice(0, 8).forEach((session) => {
      const row = element("div", "record-row");
      const info = element("div", "record-info");
      info.append(element("div", "record-title", session.cwd || session.session_id || "会话"), element("div", "record-meta", `${session.session_id || ""}${session.updated ? ` · ${shortDate(session.updated)}` : ""}`));
      const right = element("div", "record-right");
      right.append(element("span", "", `${session.turns || 0} 轮`));
      if (guard.enabled) right.append(element("small", "", `模型 ${session.modelRequests || 0}/${guard.threshold}`));
      row.append(info, right);
      sessionsList.append(row);
    });
    const jobsList = $("jobs-list");
    jobsList.replaceChildren();
    if (!jobs.length) jobsList.append(element("div", "record-empty", "尚无规则执行记录。达到触发轮次后，执行结果会显示在这里。"));
    jobs.slice(0, 10).forEach((job) => {
      const row = element("div", "record-row");
      const info = element("div", "record-info");
      const label = actions[job.action] && actions[job.action].label || job.action || "规则动作";
      const thresholdLabel = job.rule_id === "model-turn-guard"
        ? `第 ${job.threshold_turn || "—"} 次模型请求`
        : `第 ${job.threshold_turn || "—"} 轮`;
      info.append(element("div", "record-title", `${label} · ${thresholdLabel}`));
      const details = [job.rule_id || "", shortDate(job.updated || job.created), job.error || ""].filter(Boolean);
      info.append(element("div", "record-meta", details.join(" · ")));
      const badge = element("span", `record-state${["failed", "error", "unknown"].includes(job.state) ? " is-error" : ""}`, stateLabels[job.state] || job.state || "等待执行");
      row.append(info, badge);
      jobsList.append(row);
    });
  }

  function updateControls(savedMessage) {
    const changed = dirty();
    $("global-enabled").disabled = !connected || saving || loading;
    $("global-enabled").checked = draft && draft.enabled !== false;
    const sessions = snapshot && snapshot.status && Array.isArray(snapshot.status.sessions)
      ? snapshot.status.sessions : [];
    $("progress-session").disabled = !connected || saving || loading || !sessions.length;
    $("global-state").textContent = !connected ? "未连接" : draft.enabled === false ? "已暂停" : "运行中";
    ["add-rule", "preset-notify", "preset-handoff", "reload-state"].forEach((id) => { $(id).disabled = !connected || saving || loading; });
    $("save-config").disabled = !connected || !changed || saving || loading;
    $("discard-changes").disabled = !changed || saving || loading;
    $("save-config").textContent = saving ? "正在保存…" : "保存配置 ↗";
    $("save-status").className = `save-status${changed ? " is-dirty" : connected ? " is-saved" : ""}`;
    $("save-status-text").textContent = saving ? "正在写入本机配置" : loading ? "正在刷新配置" : savedMessage || (changed ? "有尚未保存的变更" : connected ? "配置已保存" : "等待插件连接");
    document.querySelectorAll(".rule-controls button,.rule-controls input").forEach((node) => { node.disabled = saving || loading; });
  }

  function nextId(prefix) {
    const ids = new Set((draft.rules || []).map((rule) => rule.id));
    if (!ids.has(prefix)) return prefix;
    let suffix = 2;
    while (ids.has(`${prefix}-${suffix}`)) suffix += 1;
    return `${prefix}-${suffix}`;
  }

  function openRule(index = null) {
    editingIndex = index;
    const rule = index === null ? { id: nextId("rule"), enabled: true, threshold: 95, repeat: true, action: "handoff" } : draft.rules[index];
    $("rule-template").value = "";
    $("rule-dialog-title").textContent = index === null ? "新增规则" : "编辑规则";
    document.querySelector(".template-field").hidden = index !== null;
    $("rule-id").value = rule.id;
    $("rule-id").disabled = index !== null;
    $("rule-threshold").value = String(rule.threshold);
    $("rule-action").value = rule.action;
    $("rule-repeat").value = String(rule.repeat !== false);
    $("rule-enabled").checked = rule.enabled !== false;
    $("rule-message").value = rule.message || "";
    $("rule-prompt").value = rule.prompt || "";
    $("rule-form-error").hidden = true;
    updateActionFields();
    $("rule-dialog").showModal();
    (index === null ? $("rule-id") : $("rule-threshold")).focus();
  }

  function updateActionFields() {
    const action = $("rule-action").value;
    $("action-description").textContent = actions[action].description;
    $("message-field").hidden = action !== "notify";
    $("prompt-field").hidden = action === "notify";
    $("rule-prompt").required = action === "prompt";
    $("prompt-label").textContent = action === "prompt" ? "自定义提示（必填）" : "附加要求（可选）";
    $("prompt-hint").textContent = action === "prompt" ? "写清需要继续执行的具体事项，此提示会发给当前会话。" : "在默认动作基础上，补充你希望保留的内容。";
  }

  const ruleTemplates = {
    "goal-review": {
      id: "goal-review", threshold: 20, action: "prompt", repeat: true,
      prompt: "回顾当前会话的目标和约束。用简短清单指出已经完成的部分、尚未完成的部分，以及是否需要调整接下来的计划。不要执行清单之外的新工作。",
    },
    "quality-review": {
      id: "quality-review", threshold: 40, action: "prompt", repeat: true,
      prompt: "检查当前工作最近的实现或结论：指出可能的错误、遗漏和未验证假设，并给出最重要的下一步。没有发现问题时请明确说明。",
    },
    "break-reminder": {
      id: "break-reminder", threshold: 80, action: "notify", repeat: true,
      message: "已完成 {turns} 轮，适合暂停一下或回顾当前进度。",
    },
    "progress-checkpoint": {
      id: "progress-checkpoint", threshold: 60, action: "checkpoint", repeat: true,
      prompt: "重点记录当前目标、关键约束、已完成事项、验证结果和明确的下一步。",
    },
    "context-handoff": {
      id: "context-handoff", threshold: 95, action: "handoff", repeat: true,
      prompt: "交接摘要中清楚区分已完成、未完成和需要用户决定的事项。",
    },
  };

  $("rule-template").addEventListener("change", () => {
    const template = ruleTemplates[$("rule-template").value];
    if (!template) return;
    const id = nextId(template.id);
    $("rule-id").value = id;
    $("rule-threshold").value = String(template.threshold);
    $("rule-action").value = template.action;
    $("rule-repeat").value = String(template.repeat);
    $("rule-message").value = template.message || "";
    $("rule-prompt").value = template.prompt || "";
    updateActionFields();
  });

  function confirmAction(title, message, accept) {
    if (confirmationResolve) confirmationResolve(false);
    $("confirm-title").textContent = title;
    $("confirm-message").textContent = message;
    $("confirm-accept").textContent = accept;
    $("confirm-dialog").returnValue = "cancel";
    $("confirm-dialog").showModal();
    return new Promise((resolve) => { confirmationResolve = resolve; });
  }

  $("confirm-dialog").addEventListener("close", () => {
    if (confirmationResolve) confirmationResolve($("confirm-dialog").returnValue === "accept");
    confirmationResolve = null;
  });
  $("rule-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const id = $("rule-id").value.trim();
    const threshold = Number($("rule-threshold").value);
    const action = $("rule-action").value;
    let error = "";
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(id)) error = "规则 ID 需以字母或数字开头，使用 1–64 位字母、数字、短横线或下划线。";
    else if (draft.rules.some((rule, index) => rule.id === id && index !== editingIndex)) error = "这个规则 ID 已存在，请换一个。";
    else if (!Number.isSafeInteger(threshold) || threshold < 1) error = "触发轮次需要是大于 0 的整数。";
    else if (action === "prompt" && !$("rule-prompt").value.trim()) error = "请填写需要执行的自定义提示。";
    if (error) { $("rule-form-error").textContent = error; $("rule-form-error").hidden = false; return; }
    const rule = editingIndex === null ? {} : clone(draft.rules[editingIndex]);
    Object.assign(rule, { id, threshold, action, repeat: $("rule-repeat").value === "true", enabled: $("rule-enabled").checked });
    if (action === "notify") rule.message = $("rule-message").value || "已完成 {turns} 轮";
    else if ($("rule-prompt").value.trim()) rule.prompt = $("rule-prompt").value;
    else delete rule.prompt;
    if (editingIndex === null) draft.rules.push(rule);
    else draft.rules[editingIndex] = rule;
    $("rule-dialog").close(); renderRules(); updateControls();
    toast("规则已应用到草稿，保存配置后生效。");
  });
  $("rule-action").addEventListener("change", updateActionFields);
  $("close-rule-dialog").addEventListener("click", () => $("rule-dialog").close());
  $("cancel-rule").addEventListener("click", () => $("rule-dialog").close());
  $("add-rule").addEventListener("click", () => openRule());
  $("global-enabled").addEventListener("change", () => {
    draft.enabled = $("global-enabled").checked;
    renderRules();
    updateControls();
  });
  $("progress-session").addEventListener("change", () => {
    selectedSessionKey = $("progress-session").value || null;
    renderRules();
    renderActivity();
  });
  $("preset-notify").addEventListener("click", () => {
    draft.rules.push({ id: nextId("notify-80"), enabled: true, threshold: 80, repeat: true, action: "notify", message: "已完成 {turns} 轮，适合检查一下当前进度。" });
    renderRules(); updateControls(); toast("已添加 80 轮提醒，保存后生效。");
  });
  $("preset-handoff").addEventListener("click", () => {
    draft.rules.push({ id: nextId("handoff-95"), enabled: true, threshold: 95, repeat: true, action: "handoff" });
    renderRules(); updateControls(); toast("已添加 95 轮摘要续接，保存后生效。");
  });
  $("discard-changes").addEventListener("click", async () => {
    if (await confirmAction("撤销尚未保存的变更？", "规则将恢复到最近保存的配置。已经记录的会话轮次不受影响。", "撤销变更")) {
      draft = clone(snapshot.config); renderRules(); updateControls(); $("connection-banner").hidden = true; toast("已恢复最近保存的配置。");
    }
  });

  async function refresh(confirmDirty) {
    if (loading || saving) return;
    if (dirty() && confirmDirty && !await confirmAction("重新载入配置？", "重新载入会放弃面板内尚未保存的变更，并读取本机最新配置。", "放弃变更并载入")) return;
    if (dirty() && !confirmDirty) {
      loading = true; updateControls();
      try {
        const value = await callTool("turn_guard_get_settings", {});
        snapshot.status = value.status; renderActivity(); renderRules(); toast("记录已刷新，尚未保存的配置已保留。");
      } catch (error) { banner(error.message, "error"); }
      finally { loading = false; updateControls(); }
      return;
    }
    loading = true; updateControls();
    try { applyState(await callTool("turn_guard_get_settings", {})); $("connection-banner").hidden = true; }
    catch (error) { banner(error.message, "error", true); }
    finally { loading = false; updateControls(); }
  }
  $("reload-state").addEventListener("click", () => refresh(false));
  $("save-config").addEventListener("click", async () => {
    if (!dirty() || saving || loading) return;
    saving = true; updateControls();
    try {
      const value = await callTool("turn_guard_save_settings", { config: clone(draft), revision: snapshot.revision });
      applyState(value); banner("配置已保存，后续会话事件将使用这些规则。", "success"); toast("配置已保存。");
    } catch (error) {
      if (error.code === "conflict" || error.code === 409) banner("配置已在其他位置更新。你的变更仍保留在面板中，请重新载入最新配置后再编辑。", "error", true);
      else banner(`保存失败：${error.message} 你的变更仍保留在面板中。`, "error");
    } finally { saving = false; updateControls(); }
  });

  window.addEventListener("beforeunload", (event) => { if (dirty()) { event.preventDefault(); event.returnValue = ""; } });
  let lastHeight = 0;
  let resizeTimer;
  function announceSize() {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      const height = Math.ceil(document.documentElement.scrollHeight);
      if (connected && height !== lastHeight) {
        lastHeight = height;
        send({ method: "ui/notifications/size-changed", params: { height } });
      }
    }, 100);
  }
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(announceSize).observe(document.body);

  async function initialize() {
    if (window.parent === window) {
      banner("请从 Turn Guard 插件打开设置面板，即可在会话中编辑和保存规则。", "info");
      updateControls(); return;
    }
    try {
      await rpc("ui/initialize", {
        protocolVersion: "2026-01-26",
        appInfo: { name: "codex-turn-guard-settings", version: "0.6.3" },
        appCapabilities: { availableDisplayModes: ["inline", "fullscreen"] },
      });
      send({ method: "ui/notifications/initialized", params: {} });
      loading = true;
      applyState(await callTool("turn_guard_get_settings", {}));
      $("connection-banner").hidden = true;
      announceSize();
    } catch (error) { banner(error.message, "error"); }
    finally { loading = false; updateControls(); }
  }
  initialize();
})();
