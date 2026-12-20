/* WeCom Autopilot Visual Control Panel Frontend */

const TAB_META = {
  overview: {
    title: "总览与模拟沙盒",
    subtitle: "查看系统状态，随时模拟外部群/单聊消息测试当前回复逻辑与操作流",
    saveable: false,
  },
  reply: {
    title: "回复逻辑编排",
    subtitle: "手动调整外部群消息类型过滤（无需@我）、意图触发提示词、回复模板与安全兜底规则",
    saveable: true,
  },
  flows: {
    title: "Web 操作流编排",
    subtitle: "可视化编排 Playwright 网页步骤（含智能多源选店消歧、双击、下拉、弹窗确认），绑定回复模板并实时试跑",
    saveable: true,
  },
  stores: {
    title: "门店识别与别名映射",
    subtitle: "配置精准门店商户ID别名、同事/机器人过滤规则，并实时测试多门店搜索消歧",
    saveable: true,
  },
  whitelist: {
    title: "白名单与企微区域",
    subtitle: "管理外部客户单聊/群聊白名单，并可视化校准企业微信 5.0.16 窗口区域坐标",
    saveable: true,
  },
  providers: {
    title: "大模型 API 通道",
    subtitle: "支持主流云端与国内直连 API 故障切换，以及 LM Studio 本地多模态模型（随时一键启停、释放显存）",
    saveable: true,
  },
  logs: {
    title: "人工处理与自动记忆",
    subtitle: "在待人工队列中确认正确门店或意图，系统自动沉淀同人/同店/相似案例记忆，下次自动判断",
    saveable: false,
  },
};

const CARRIER_LABELS = [
  { key: "text", label: "纯文本 (text)" },
  { key: "image", label: "图片 / 截图 (image)" },
  { key: "file", label: "文件 (file)" },
  { key: "card", label: "链接 / 卡片 (card)" },
  { key: "voice", label: "语音 (voice)" },
  { key: "emoji", label: "纯表情 (emoji)" },
  { key: "system", label: "系统通知 (system)" },
  { key: "recall", label: "撤回提示 (recall)" },
];

const STEP_TYPES = [
  { value: "goto", label: "打开网页 (goto)" },
  { value: "select_yinxing_store", label: "银杏智能多源选店消歧 (select_yinxing_store)" },
  { value: "select_yinxing_cancel_coupons", label: "银杏双池智能选券作废：子门店+主连锁、按券名/面额+待使用匹配 (select_yinxing_cancel_coupons)" },
  { value: "select_yinxing_issue_coupon", label: "银杏子门店智能选券发放：仅子门店、剔除限领过期、全区域优先 (select_yinxing_issue_coupon)" },
  { value: "clear_yinxing_netfee_balances", label: "银杏清空网费：查本金与赠送后依次「清除本金」+「扣除全部赠送」 (clear_yinxing_netfee_balances)" },
  { value: "check_coupon_checkboxes", label: "校验券张数并精确勾选前N张 (check_coupon_checkboxes)" },
  { value: "compute_points_input", label: "读取当前积分计算加减并拦截不足 (compute_points_input)" },
  { value: "fill", label: "输入框填值 (fill)" },
  { value: "click", label: "点击按钮/元素 (click)" },
  { value: "dblclick", label: "双击元素 (dblclick)" },
  { value: "select_option", label: "下拉框选值 (select_option)" },
  { value: "press", label: "按下键盘按键 (press)" },
  { value: "wait_selector", label: "等待页面元素出现 (wait_selector)" },
  { value: "wait_ms", label: "固定等待毫秒 (wait_ms)" },
  { value: "extract_text", label: "抓取页面文本存变量 (extract_text)" },
  { value: "screenshot", label: "保存当前步骤截图 (screenshot)" },
];

const state = {
  activeTab: "overview",
  overview: null,
  replyLogic: null,
  actionFlows: null,
  selectedFlowIdx: 0,
  storeAliases: null,
  storeCatalog: null,
  selectedChainIdx: 0,
  whitelistRoi: null,
  providersData: null,
  logsData: null,
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg, kind = "ok") {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = `toast ${kind}`;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3000);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `请求失败 (${res.status})`);
  }
  return data;
}

/* ---------------- Tab Routing ---------------- */
function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tab}`);
  });
  const meta = TAB_META[tab];
  document.getElementById("pageTitle").textContent = meta.title;
  document.getElementById("pageSubtitle").textContent = meta.subtitle;
  document.getElementById("btnSaveTab").classList.toggle("hidden", !meta.saveable);
  loadTab(tab);
}

async function loadTab(tab) {
  try {
    if (tab === "overview") await loadOverview();
    else if (tab === "reply") await loadReplyLogic();
    else if (tab === "flows") await loadActionFlows();
    else if (tab === "stores") await loadStoreAliases();
    else if (tab === "whitelist") await loadWhitelistRoi();
    else if (tab === "providers") await loadProviders();
    else if (tab === "logs") await loadLogs();
  } catch (err) {
    showToast(err.message, "err");
  }
}

/* ---------------- TAB 1: Overview & Simulator ---------------- */
async function loadOverview() {
  const data = await api("/api/overview");
  state.overview = data;

  document.getElementById("sidebarWecomMeta").textContent = `企微 ${data.wecom_version} · ${data.wecom_strategy}`;
  const shadowPill = document.getElementById("sideShadowPill");
  shadowPill.textContent = data.shadow_mode ? "影子模式" : "正式发送";
  shadowPill.className = `pill ${data.shadow_mode ? "pill-amber" : "pill-green"}`;

  const pausePill = document.getElementById("sidePausePill");
  const lst = data.listener || {};
  if (data.paused) {
    pausePill.textContent = "已暂停";
    pausePill.className = "pill pill-red";
  } else if (lst.running && lst.mode === "shadow") {
    pausePill.textContent = "影子监听中";
    pausePill.className = "pill pill-blue";
  } else if (lst.running) {
    pausePill.textContent = "正式监听中";
    pausePill.className = "pill pill-green";
  } else {
    pausePill.textContent = "监听未启动";
    pausePill.className = "pill pill-gray";
  }

  const pauseBtn = document.getElementById("sidePauseBtn");
  pauseBtn.textContent = data.paused ? "恢复自动处理" : "紧急暂停 (PAUSE)";

  renderListenerStatus(lst, data);

  document.getElementById("kpiShadowText").textContent = data.shadow_mode ? "影子模式" : "正式发送";
  document.getElementById("toggleShadowMode").checked = data.shadow_mode;
  document.getElementById("kpiCounts").textContent = `${data.reply_rule_count} 条规则 / ${data.action_count} 个动作`;
  document.getElementById("kpiGroupNoAt").textContent = data.group_require_at_me ? "需@我" : "免@我（按消息类型识别）";

  const readyProvs = (data.providers || []).filter((p) => p.ready);
  document.getElementById("kpiReadyProviders").textContent = `${readyProvs.length} / ${(data.providers || []).length}`;
  document.getElementById("kpiProviderNames").textContent = readyProvs.length
    ? readyProvs.map((p) => `${p.name}(${p.model})`).join(" → ")
    : "暂未配置 API Key（沙盒支持离线规则模拟）";

  document.getElementById("kpiQueueStats").textContent = `${data.stats.pending_human} 待处理 / ${data.stats.active_memories || 0} 记忆`;
  document.getElementById("kpiMemoryHint").innerHTML = `累计消息 ${data.stats.total_messages} · 记忆命中 ${data.stats.memory_hits || 0} 次 · 写操作保护：<span>${data.dry_run_writes ? "已开启" : "已关闭"}</span>`;

  renderSidebarLocalStatus(data.local_llm);
}

function renderListenerStatus(lst, overviewData) {
  const sideBtn = document.getElementById("sideListenerToggleBtn");
  if (sideBtn) {
    if (lst && lst.running) {
      sideBtn.textContent = "停止企微监听";
      sideBtn.className = "btn btn-secondary btn-full btn-sm";
      sideBtn.dataset.action = "stop";
    } else {
      sideBtn.textContent = "启动影子监听";
      sideBtn.className = "btn btn-primary btn-full btn-sm";
      sideBtn.dataset.action = "start_shadow";
    }
  }
  const pillsEl = document.getElementById("listenerStatusPills");
  const logEl = document.getElementById("listenerLogTail");
  if (!pillsEl) return;

  const wl = (overviewData && overviewData.whitelist_counts) || {};
  const wlTotal = (wl.group_exact || 0) + (wl.group_regex || 0) + (wl.direct_exact || 0) + (wl.direct_regex || 0);
  const skipWeb = overviewData ? overviewData.shadow_skip_web_browser !== false : true;
  const pills = [];
  if (lst && lst.running) {
    pills.push(
      lst.mode === "shadow"
        ? `<span class="pill pill-blue">影子试跑运行中 (PID=${esc(lst.pid)})</span>`
        : `<span class="pill pill-green">正式监听运行中 (PID=${esc(lst.pid)})</span>`
    );
    if (lst.started_at) pills.push(`<span class="pill pill-gray">启动于 ${esc(lst.started_at)}</span>`);
  } else {
    pills.push(`<span class="pill pill-gray">企微监听：未启动</span>`);
  }
  pills.push(
    wlTotal > 0
      ? `<span class="pill pill-green">白名单：${wlTotal} 条规则</span>`
      : `<span class="pill pill-red">白名单为空（请先配置测试群）</span>`
  );
  pills.push(
    skipWeb
      ? `<span class="pill pill-amber">银杏后台保护：影子模式纯推演（0 真实操作）</span>`
      : `<span class="pill pill-purple">银杏后台：联动填表（提交前刹车）</span>`
  );
  pillsEl.innerHTML = pills.join("");

  if (logEl) {
    const lines = (lst && lst.recent_logs) || [];
    logEl.textContent = lines.length
      ? lines.join("\n")
      : "尚未启动企微监听进程，点击右上角「启动影子试跑」即可开始后台监控白名单群。";
    logEl.scrollTop = logEl.scrollHeight;
  }
}

async function startListener(mode) {
  if (mode === "run" && !confirm("确认切换为【正式回复】模式？这将开始向白名单企微群实际发送回复！")) {
    return;
  }
  showToast(mode === "shadow" ? "正在启动无打扰影子试跑监听..." : "正在启动正式监听...", "ok");
  try {
    const res = await api("/api/listener/start", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    if (res.ok) showToast(res.message || "企微监听已启动", "ok");
    else showToast(res.reason || "启动失败", "err");
  } catch (err) {
    showToast(err.message, "err");
  }
  await loadOverview();
}

async function stopListener() {
  try {
    const res = await api("/api/listener/stop", { method: "POST" });
    showToast(res.message || "已停止监听", "ok");
  } catch (err) {
    showToast(err.message, "err");
  }
  await loadOverview();
}

async function captureRoiLivePreview() {
  const metaEl = document.getElementById("roiPreviewMeta");
  const wrapEl = document.getElementById("roiLivePreviewWrap");
  const imgEl = document.getElementById("roiLivePreviewImg");
  if (metaEl) metaEl.textContent = "正在通过 PrintWindow 后台截取企微窗口...";
  try {
    const res = await api("/api/roi/preview", { method: "POST" });
    if (!res.ok) {
      if (metaEl) metaEl.textContent = res.reason || "截取失败";
      showToast(res.reason || "未找到企业微信窗口", "err");
      return;
    }
    const r = res.window_rect || {};
    if (metaEl) {
      metaEl.textContent = `窗口 ${r.width}x${r.height} · 当前群名「${res.header_ocr || "-"}」· 未读红点 ${res.red_dot_count || 0} 个`;
    }
    if (imgEl && wrapEl && res.preview_url) {
      imgEl.src = res.preview_url;
      wrapEl.classList.remove("hidden");
    }
    showToast("已生成企微实景 ROI 校准图", "ok");
  } catch (err) {
    if (metaEl) metaEl.textContent = err.message;
    showToast(err.message, "err");
  }
}

function renderSidebarLocalStatus(local) {
  const pill = document.getElementById("sideLocalPill");
  const btn = document.getElementById("sideLocalToggleBtn");
  if (!pill || !btn) return;
  if (!local || !local.installed) {
    pill.textContent = "本地模型: 未安装";
    pill.className = "pill pill-gray";
    btn.textContent = "前往配置本地模型";
    btn.dataset.action = "goto";
    return;
  }
  if (local.server_running && local.loaded_count > 0) {
    const mName = (local.loaded_models[0]?.identifier || local.configured_model || "已加载").slice(0, 18);
    pill.textContent = `本地运行中 · ${mName}`;
    pill.className = "pill pill-green";
    btn.textContent = "关闭本地模型 / 释放显存";
    btn.dataset.action = "stop";
  } else if (local.server_running) {
    pill.textContent = "LM Studio 在线(显存空)";
    pill.className = "pill pill-blue";
    btn.textContent = "关闭 LM Studio 服务";
    btn.dataset.action = "stop";
  } else {
    pill.textContent = "本地模型: 已关闭(0显存)";
    pill.className = "pill pill-gray";
    btn.textContent = "启动本地识图模型";
    btn.dataset.action = "load";
  }
}

function applySimPreset(key) {
  const map = {
    combo_cancel_netfee: {
      session: "【VIP】【深圳星美电竞】售后群",
      sender: "星美电竞（万象店）客服 @微信",
      type: "group",
      carrier: "auto",
      text: "26001386核销四张50卷补200@许太仁 ",
    },
    combo_three_step: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞（南岭汇佳店）客服 @微信",
      type: "group",
      carrier: "auto",
      text: "28535195补20网费，发一张10元饮品券，再改成黄金会员",
    },
    combo_points_netfee: {
      session: "【VIP】深圳【轻酷电竞】售后群",
      sender: "轻酷棋牌+电竞京基百纳店 @轻酷电竞",
      type: "group",
      carrier: "auto",
      text: "28991518扣1000积分补20网费",
    },
    combo_cancel_reissue: {
      session: "【VIP】深圳【轻酷电竞】售后群",
      sender: "轻酷电竞壹城中心店-前台 @轻酷电竞",
      type: "group",
      carrier: "auto",
      text: "28059892核销一张4小时券再补发一张6小时券",
    },
    netfee_add: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞（南岭汇佳店）客服 @微信",
      type: "group",
      carrier: "auto",
      text: "28535195补20停车费",
    },
    netfee_batch: {
      session: "【VIP】【深圳星美电竞】售后群",
      sender: "岭悦荟店 陈灵儿 @微信",
      type: "group",
      carrier: "auto",
      text: "25688959，25688962，25688961，25688963各补17电脑重启",
    },
    update_level_text: {
      session: "【重要客户】【绵阳半糖电竞】售后群",
      sender: "活着太饿了 @微信",
      type: "group",
      carrier: "auto",
      text: "28555606 改一下临时会员螠蛇店",
    },
    single_store_reward: {
      session: "【VIP】[银杏Plus]双子星电竞",
      sender: "小u郁 @微信",
      type: "group",
      carrier: "auto",
      text: "29740932 出红奖励20",
    },
    netfee_deduct: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞吉祥店小客服 @微信",
      type: "group",
      carrier: "auto",
      text: "28985883 扣15网费 错充扣除",
    },
    issue_coupon: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞吉祥店小客服 @微信",
      type: "group",
      carrier: "auto",
      text: "28985883 补发2张10元网费赠送券",
    },
    cancel_coupon: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞吉祥店小客服 @微信",
      type: "group",
      carrier: "auto",
      text: "28985883 把那张10元网费赠送券作废一下",
    },
    staff_ignore: {
      session: "【VIP】【深圳BE电竞】售后群",
      sender: "TM玩吧-张珂",
      type: "group",
      carrier: "auto",
      text: "尊敬的业主/小伙伴，晚上好！我们即将下班...",
    },
  };
  const p = map[key];
  if (!p) return;
  document.getElementById("simSession").value = p.session;
  document.getElementById("simSender").value = p.sender;
  document.getElementById("simSessionType").value = p.type;
  document.getElementById("simCarrier").value = p.carrier;
  document.getElementById("simText").value = p.text;
}

async function runSimulation() {
  const box = document.getElementById("simResultBox");
  box.innerHTML = `<div class="empty-state">正在模拟执行...</div>`;
  try {
    const res = await api("/api/simulate", {
      method: "POST",
      body: JSON.stringify({
        session_name: document.getElementById("simSession").value.trim() || "测试群",
        session_type: document.getElementById("simSessionType").value,
        sender_name: document.getElementById("simSender").value.trim() || "客户A",
        carrier_type: document.getElementById("simCarrier").value,
        text: document.getElementById("simText").value,
        mode: document.getElementById("simMode").value,
        save_to_db: document.getElementById("simSaveDb").checked,
      }),
    });
    const out = res.outcome;
    const dec = out.decision || {};
    const statusMap = {
      shadow_ready: ["影子拟回复", "pill-green"],
      ignored: ["静默忽略（不发言）", "pill-gray"],
      need_human: ["告警转人工", "pill-red"],
      failed: ["执行失败", "pill-red"],
    };
    const [statusLabel, statusCls] = statusMap[out.status] || [out.status, "pill-blue"];

    const memHit = (dec.fields && dec.fields._memory_hit) || null;
    let html = `
      <div class="status-pill-row">
        <span class="pill ${statusCls}">${esc(statusLabel)}</span>
        <span class="pill pill-blue">载体: ${esc(res.detected_carrier)}</span>
        <span class="pill pill-gray">引擎: ${esc(out.provider_used || res.simulator_engine)}</span>
        ${dec.intent ? `<span class="pill pill-amber">意图: ${esc(dec.intent)} (${Math.round((dec.confidence || 0) * 100)}%)</span>` : ""}
        ${memHit || out.provider_used === "memory" ? `<span class="pill pill-purple">🧠 命中人工记忆${memHit?.matched_by ? `：${esc(memHit.matched_by)}` : ""}</span>` : ""}
      </div>
      <div class="small"><strong>判断说明：</strong>${esc(dec.reason || out.reason || "-")}</div>
    `;
    if (out.reply_text) {
      html += `<div><div class="small muted">拟回复文案（影子模式未发往企微）：</div><div class="reply-bubble mt-8">${esc(out.reply_text)}</div></div>`;
    }
    if (dec.actions && dec.actions.length >= 2) {
      const stepsBadge = dec.actions
        .map((a, i) => `<span class="pill pill-purple">步骤${i + 1}: ${esc(a.intent)}</span>`)
        .join(" → ");
      html += `<div class="mt-8"><div class="small muted">综合工作流顺序编排（扣除/核销前置，任一步失败自动中止）：</div><div class="status-pill-row mt-8">${stepsBadge}</div><pre class="code-box mt-8">${esc(JSON.stringify(dec.actions, null, 2))}</pre></div>`;
    }
    if (dec.fields && Object.keys(dec.fields).length) {
      html += `<div><div class="small muted">提取到的客户字段（已还原脱敏）：</div><pre class="code-box mt-8">${esc(JSON.stringify(dec.fields, null, 2))}</pre></div>`;
    }
    if (out.action_result) {
      html += `<div><div class="small muted">Web 操作执行详情：</div><pre class="code-box mt-8">${esc(JSON.stringify(out.action_result, null, 2))}</pre></div>`;
    }
    box.innerHTML = html;
    if (document.getElementById("simSaveDb").checked) loadOverview();
  } catch (err) {
    box.innerHTML = `<div class="empty-state" style="color:#dc2626">${esc(err.message)}</div>`;
  }
}

/* ---------------- TAB 2: Reply Logic Studio ---------------- */
async function loadReplyLogic() {
  state.replyLogic = await api("/api/reply-logic");
  renderReplyLogic();
}

function renderReplyLogic() {
  const d = state.replyLogic;
  document.getElementById("rlRequireAtMe").checked = !!d.group_policy.require_at_me;
  document.getElementById("rlMaskPii").checked = !!d.mask_pii;
  document.getElementById("rlMinConf").value = d.min_confidence;
  document.getElementById("rlMinConfVal").textContent = Number(d.min_confidence).toFixed(2);

  // Carrier policy grid
  const cGrid = document.getElementById("carrierPolicyGrid");
  cGrid.innerHTML = CARRIER_LABELS.map((c) => {
    let mode = "classify";
    if (d.group_policy.ignore_carrier_types.includes(c.key)) mode = "ignore";
    else if (d.group_policy.human_carrier_types.includes(c.key)) mode = "human";
    return `
      <div class="carrier-item">
        <strong>${esc(c.label)}</strong>
        <select data-carrier-key="${c.key}">
          <option value="classify" ${mode === "classify" ? "selected" : ""}>进入 AI 识别</option>
          <option value="ignore" ${mode === "ignore" ? "selected" : ""}>静默忽略</option>
          <option value="human" ${mode === "human" ? "selected" : ""}>直接转人工</option>
        </select>
      </div>
    `;
  }).join("");

  cGrid.querySelectorAll("select").forEach((sel) => {
    sel.addEventListener("change", () => {
      const k = sel.dataset.carrierKey;
      const gp = state.replyLogic.group_policy;
      gp.ignore_carrier_types = gp.ignore_carrier_types.filter((x) => x !== k);
      gp.human_carrier_types = gp.human_carrier_types.filter((x) => x !== k);
      if (sel.value === "ignore") gp.ignore_carrier_types.push(k);
      else if (sel.value === "human") gp.human_carrier_types.push(k);
    });
  });

  renderTagList("ignorePhraseTags", d.group_policy.ignore_short_phrases, false, (idx) => {
    d.group_policy.ignore_short_phrases.splice(idx, 1);
    renderReplyLogic();
  });
  renderTagList("sensitiveKwTags", d.sensitive_keywords, true, (idx) => {
    d.sensitive_keywords.splice(idx, 1);
    renderReplyLogic();
  });

  // Reply rules
  const actions = d.available_actions || [];
  const rulesEl = document.getElementById("replyRulesContainer");
  if (!d.rules.length) {
    rulesEl.innerHTML = `<div class="empty-state">暂无自定义回复规则，点击右上角“+ 新增回复规则”创建</div>`;
  } else {
    rulesEl.innerHTML = d.rules
      .map((rule, i) => {
        const actionOptions = actions
          .map(
            (a) =>
              `<option value="${esc(a.name)}" ${a.name === rule.intent ? "selected" : ""}>${esc(a.name)} - ${esc(
                (a.description || "").slice(0, 28)
              )}</option>`
          )
          .join("");
        const isCustomIntent = rule.intent && !actions.some((a) => a.name === rule.intent);
        return `
        <div class="item-card" data-rule-idx="${i}">
          <div class="item-card-head">
            <div class="item-card-head-left">
              <label class="switch">
                <input type="checkbox" class="rule-enabled" ${rule.enabled ? "checked" : ""} />
                <span class="slider"></span>
              </label>
              <strong>#${i + 1} ${esc(rule.name || "未命名规则")}</strong>
              <span class="pill ${rule.reply_mode === "template" ? "pill-blue" : "pill-amber"}">${
          rule.reply_mode === "template" ? "固定模板回复" : "AI 润色回复"
        }</span>
            </div>
            <div class="item-card-actions">
              <button class="btn btn-secondary btn-xs rule-del">删除</button>
            </div>
          </div>

          <div class="field-row-3">
            <label class="field">
              <span>规则名称</span>
              <input type="text" class="rule-name" value="${esc(rule.name)}" />
            </label>
            <label class="field">
              <span>绑定意图 / Web 动作 ID</span>
              <select class="rule-intent-select">
                <option value="">-- 仅文本回复（不调动作）--</option>
                ${actionOptions}
                ${isCustomIntent ? `<option value="${esc(rule.intent)}" selected>${esc(rule.intent)} (自定义)</option>` : ""}
              </select>
            </label>
            <label class="field">
              <span>回复生成方式</span>
              <select class="rule-mode">
                <option value="template" ${rule.reply_mode === "template" ? "selected" : ""}>固定模板填空（最稳）</option>
                <option value="llm" ${rule.reply_mode === "llm" ? "selected" : ""}>AI 基于执行结果润色</option>
              </select>
            </label>
          </div>

          <label class="field">
            <span>触发场景说明（会注入大模型 Prompt，告诉它什么消息命中此规则）</span>
            <input type="text" class="rule-hint" value="${esc(rule.trigger_hint)}" placeholder="例如：客户询问订单物流状态并提供了单号或手机号" />
          </label>

          <label class="field ${rule.reply_mode === "template" ? "" : "hidden"}">
            <span>固定回复模板</span>
            <textarea class="rule-template" rows="2">${esc(rule.template)}</textarea>
            <div class="var-bar">
              <span class="muted small">点击插入变量：</span>
              ${["{summary}", "{store_keyword}", "{uid}", "{money}", "{coupon_name}", "{target_level}", "{op_result}"]
                .map((v) => `<button type="button" class="btn btn-chip btn-xs insert-var" data-var="${v}">${v}</button>`)
                .join("")}
            </div>
          </label>

          <label class="field ${rule.reply_mode === "llm" ? "" : "hidden"}">
            <span>AI 润色附加指令（例如要求分段、带引导语、禁止承诺时效等）</span>
            <textarea class="rule-guidance" rows="2">${esc(rule.llm_guidance)}</textarea>
          </label>
        </div>`;
      })
      .join("");

    rulesEl.querySelectorAll(".item-card").forEach((card) => {
      const idx = Number(card.dataset.ruleIdx);
      const r = state.replyLogic.rules[idx];
      card.querySelector(".rule-enabled").addEventListener("change", (e) => (r.enabled = e.target.checked));
      card.querySelector(".rule-name").addEventListener("input", (e) => (r.name = e.target.value));
      card.querySelector(".rule-intent-select").addEventListener("change", (e) => (r.intent = e.target.value));
      card.querySelector(".rule-mode").addEventListener("change", (e) => {
        r.reply_mode = e.target.value;
        renderReplyLogic();
      });
      card.querySelector(".rule-hint").addEventListener("input", (e) => (r.trigger_hint = e.target.value));
      const tplEl = card.querySelector(".rule-template");
      tplEl.addEventListener("input", (e) => (r.template = e.target.value));
      card.querySelector(".rule-guidance").addEventListener("input", (e) => (r.llm_guidance = e.target.value));
      card.querySelector(".rule-del").addEventListener("click", () => {
        state.replyLogic.rules.splice(idx, 1);
        renderReplyLogic();
      });
      card.querySelectorAll(".insert-var").forEach((btn) => {
        btn.addEventListener("click", () => {
          tplEl.value += btn.dataset.var;
          r.template = tplEl.value;
          tplEl.focus();
        });
      });
    });
  }

  document.getElementById("rlTonePrompt").value = d.reply_global.reply_tone_prompt || "";
  document.getElementById("tplMissingFields").value = d.templates.missing_fields || "";
  document.getElementById("tplActionFailed").value = d.templates.action_failed || "";
  document.getElementById("tplDefaultReply").value = d.templates.default_reply || "";
}

function renderTagList(containerId, items, warnStyle, onDelete) {
  const el = document.getElementById(containerId);
  el.innerHTML = items
    .map(
      (txt, idx) =>
        `<span class="tag ${warnStyle ? "tag-warn" : ""}">${esc(txt)}<button type="button" data-idx="${idx}">×</button></span>`
    )
    .join("");
  el.querySelectorAll("button").forEach((b) => {
    b.addEventListener("click", () => onDelete(Number(b.dataset.idx)));
  });
}

async function saveReplyLogic() {
  const d = state.replyLogic;
  d.group_policy.require_at_me = document.getElementById("rlRequireAtMe").checked;
  d.mask_pii = document.getElementById("rlMaskPii").checked;
  d.min_confidence = Number(document.getElementById("rlMinConf").value);
  d.reply_global.reply_tone_prompt = document.getElementById("rlTonePrompt").value;
  d.templates.missing_fields = document.getElementById("tplMissingFields").value;
  d.templates.action_failed = document.getElementById("tplActionFailed").value;
  d.templates.default_reply = document.getElementById("tplDefaultReply").value;

  await api("/api/reply-logic", {
    method: "PUT",
    body: JSON.stringify({
      reply_global: d.reply_global,
      rules: d.rules,
      templates: d.templates,
      group_policy: d.group_policy,
      min_confidence: d.min_confidence,
      mask_pii: d.mask_pii,
      sensitive_keywords: d.sensitive_keywords,
    }),
  });
  showToast("回复逻辑已保存并生效");
}

/* ---------------- TAB 3: Web Action Flow Builder ---------------- */
async function loadActionFlows() {
  state.actionFlows = await api("/api/action-flows");
  if (state.selectedFlowIdx >= state.actionFlows.flows.length) {
    state.selectedFlowIdx = Math.max(0, state.actionFlows.flows.length - 1);
  }
  renderActionFlows();
}

function renderActionFlows() {
  const d = state.actionFlows;
  document.getElementById("waBaseUrl").value = d.web_actions.base_url || "http://8.156.41.136:8445";
  const skipEl = document.getElementById("waShadowSkipBrowser");
  if (skipEl) skipEl.checked = d.web_actions.shadow_skip_web_browser !== false;
  document.getElementById("waDryRunWrites").checked = !!d.web_actions.dry_run_writes;
  document.getElementById("waHeadless").checked = !!d.web_actions.headless;
  document.getElementById("waTimeoutMs").value = d.web_actions.action_timeout_ms || 20000;
  document.getElementById("waLoginKeywords").value = (d.web_actions.login_expired_url_keywords || []).join(",");

  document.getElementById("builtinActionTags").innerHTML = (d.builtin_actions || [])
    .map((a) => `<span class="tag">${esc(a.name)}</span>`)
    .join("");

  const listEl = document.getElementById("flowList");
  if (!d.flows.length) {
    listEl.innerHTML = `<div class="muted small">暂无操作流，点击“+ 新建”</div>`;
  } else {
    listEl.innerHTML = d.flows
      .map(
        (f, i) => `
      <div class="flow-list-item ${i === state.selectedFlowIdx ? "active" : ""}" data-flow-idx="${i}">
        <div class="item-card-head">
          <strong>${esc(f.title || f.name)}</strong>
          <span class="pill ${f.risk_level === "write" ? "pill-red" : "pill-blue"}">${
          f.risk_level === "write" ? "写操作" : "只读"
        }</span>
        </div>
        <div class="muted small">${esc(f.name)} · ${f.steps.length} 步 ${f.enabled ? "" : "· 已禁用"}</div>
      </div>`
      )
      .join("");
    listEl.querySelectorAll(".flow-list-item").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedFlowIdx = Number(el.dataset.flowIdx);
        renderActionFlows();
      });
    });
  }

  renderFlowEditor();
}

function renderFlowEditor() {
  const panel = document.getElementById("flowEditorPanel");
  const flow = state.actionFlows.flows[state.selectedFlowIdx];
  if (!flow) {
    panel.innerHTML = `<div class="empty-state">点击左侧“+ 新建”创建一个可视化 Web 操作流</div>`;
    return;
  }

  const reqStr = (flow.required_fields || []).map((f) => `${f.name}:${f.label || f.name}`).join(", ");
  const optStr = (flow.optional_fields || []).map((f) => `${f.name}:${f.label || f.name}`).join(", ");

  const stepsHtml = (flow.steps || [])
    .map((st, idx) => {
      const typeOpts = STEP_TYPES.map(
        (t) => `<option value="${t.value}" ${t.value === st.type ? "selected" : ""}>${t.label}</option>`
      ).join("");

      let paramFields = "";
      if (st.type === "goto") {
        paramFields = `
          <label class="field">
            <span>目标 URL（支持 {{字段名}} 占位符）</span>
            <input type="text" class="st-url" value="${esc(st.url)}" placeholder="https://erp.example.com/order?id={{order_no}}" />
          </label>`;
      } else if (st.type === "select_yinxing_store") {
        paramFields = `
          <label class="field">
            <span>兜底搜索关键词模板（自动结合精准别名 > 正文 > 群昵称 > 群名品牌城市渐进搜店并消歧）</span>
            <input type="text" class="st-value" value="${esc(st.value || "{{store_keyword}}")}" placeholder="{{store_keyword}}" />
          </label>`;
      } else if (st.type === "select_yinxing_cancel_coupons") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>待核销券关键词（支持 {{coupon_keyword}}；仅按券名+面额+待使用模糊匹配，先查子门店再查主连锁）</span>
              <input type="text" class="st-value" value="${esc(st.value || "{{coupon_keyword}}")}" placeholder="{{coupon_keyword}}" />
            </label>
            <label class="field">
              <span>单次查询超时（毫秒）</span>
              <input type="number" class="st-timeout" value="${st.timeout_ms || 15000}" />
            </label>
          </div>`;
      } else if (st.type === "select_yinxing_issue_coupon") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>待发子门店券名（支持 {{coupon_name}}；自动搜 2小时/三小时/通宵/夜机/早包/早鸟/早机，剔除限领过期，优先全区域）</span>
              <input type="text" class="st-value" value="${esc(st.value || "{{coupon_name}}")}" placeholder="{{coupon_name}}" />
            </label>
            <label class="field">
              <span>单次查询超时（毫秒）</span>
              <input type="number" class="st-timeout" value="${st.timeout_ms || 12000}" />
            </label>
          </div>`;
      } else if (st.type === "clear_yinxing_netfee_balances") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>清空范围（all=本金+赠送 / principal=仅清除本金 / gift=仅扣除全部赠送，支持 {{clear_scope}}）</span>
              <input type="text" class="st-value" value="${esc(st.value || "{{clear_scope}}")}" placeholder="{{clear_scope}}" />
            </label>
            <label class="field">
              <span>默认范围</span>
              <input type="text" class="st-default" value="${esc(st.default_value || "all")}" placeholder="all" />
            </label>
          </div>`;
      } else if (st.type === "check_coupon_checkboxes") {
        paramFields = `
          <div class="field-row-3">
            <label class="field">
              <span>优惠券勾选框选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector || ".classic-main tbody tr:not(.empty-row) .cp-chk")}" />
            </label>
            <label class="field">
              <span>目标核销张数（支持 {{quantity}}）</span>
              <input type="text" class="st-value" value="${esc(st.value || "{{quantity}}")}" placeholder="{{quantity}}" />
            </label>
            <label class="field">
              <span>默认张数</span>
              <input type="text" class="st-default" value="${esc(st.default_value || "1")}" placeholder="1" />
            </label>
          </div>`;
      } else if (st.type === "compute_points_input") {
        paramFields = `
          <label class="field">
            <span>积分输入框选择器（自动读取会员信息查询回填的当前积分，计算 points_delta / target_points 并拦截积分不足）</span>
            <input type="text" class="st-selector" value="${esc(st.selector || 'label.ifield:has-text("积分") input')}" />
          </label>`;
      } else if (st.type === "fill") {
        paramFields = `
          <div class="field-row-3">
            <label class="field">
              <span>CSS / Playwright 选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" placeholder='input[data-top="uid"]' />
            </label>
            <label class="field">
              <span>填入内容（支持 {{字段名}}）</span>
              <input type="text" class="st-value" value="${esc(st.value)}" placeholder="{{uid}}" />
            </label>
            <label class="field">
              <span>空值默认回填（可选）</span>
              <input type="text" class="st-default" value="${esc(st.default_value)}" placeholder="如 1" />
            </label>
          </div>`;
      } else if (st.type === "click") {
        paramFields = `
          <div class="field-row-3">
            <label class="field">
              <span>CSS / Playwright 选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" placeholder='.classic-main button.btn:has-text("补网费")' />
            </label>
            <label class="check-inline" style="margin-top:20px;">
              <input type="checkbox" class="st-final" ${st.is_final_submit ? "checked" : ""} />
              <span>标记为“最终提交按钮”（写保护拦截点）</span>
            </label>
            <label class="check-inline" style="margin-top:20px;">
              <input type="checkbox" class="st-dialog" ${st.accept_dialog ? "checked" : ""} />
              <span>自动确认浏览器 confirm 弹窗</span>
            </label>
          </div>`;
      } else if (st.type === "dblclick") {
        paramFields = `
          <label class="field">
            <span>要双击的 CSS / Playwright 选择器（如发券左表首行）</span>
            <input type="text" class="st-selector" value="${esc(st.selector)}" placeholder='tr[data-issue-cand="0"]' />
          </label>`;
      } else if (st.type === "select_option") {
        paramFields = `
          <div class="field-row-3">
            <label class="field">
              <span>下拉框选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" placeholder='label.ifield:has-text("改成等级") select' />
            </label>
            <label class="field">
              <span>目标选项文案（支持模糊匹配）</span>
              <input type="text" class="st-value" value="${esc(st.value)}" placeholder="{{target_level}}" />
            </label>
            <label class="field">
              <span>空值默认选项（可选）</span>
              <input type="text" class="st-default" value="${esc(st.default_value)}" />
            </label>
          </div>`;
      } else if (st.type === "press") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>选择器（留空表示全局按键）</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" />
            </label>
            <label class="field">
              <span>按键名</span>
              <input type="text" class="st-key" value="${esc(st.key || "Enter")}" />
            </label>
          </div>`;
      } else if (st.type === "wait_selector") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>等待出现的选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" />
            </label>
            <label class="field">
              <span>超时 (ms)</span>
              <input type="number" class="st-timeout" value="${st.timeout_ms || 10000}" />
            </label>
          </div>`;
      } else if (st.type === "wait_ms") {
        paramFields = `
          <label class="field">
            <span>等待毫秒数 (ms)</span>
            <input type="number" class="st-ms" value="${st.ms || 1000}" />
          </label>`;
      } else if (st.type === "extract_text") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>要抓取文本的选择器</span>
              <input type="text" class="st-selector" value="${esc(st.selector)}" placeholder=".order-status" />
            </label>
            <label class="field">
              <span>保存为输出变量名（可在回复模板中用 {{变量名}}）</span>
              <input type="text" class="st-saveas" value="${esc(st.save_as)}" placeholder="status_text" />
            </label>
          </div>`;
      } else if (st.type === "screenshot") {
        paramFields = `<div class="muted small">将在 logs/screenshots/ 下保存当前浏览器画面截图</div>`;
      }

      return `
      <div class="step-card" data-step-idx="${idx}">
        <div class="step-head">
          <div class="item-card-head-left">
            <span class="step-num">${idx + 1}</span>
            <select class="st-type compact-select" style="width:240px;">${typeOpts}</select>
            <input type="text" class="st-label" value="${esc(st.label)}" placeholder="步骤备注" style="padding:5px 8px;border:1px solid #cbd5e1;border-radius:6px;width:200px;" />
          </div>
          <div class="item-card-actions">
            <button type="button" class="btn btn-secondary btn-xs st-up" ${idx === 0 ? "disabled" : ""}>↑</button>
            <button type="button" class="btn btn-secondary btn-xs st-down" ${idx === flow.steps.length - 1 ? "disabled" : ""}>↓</button>
            <button type="button" class="btn btn-secondary btn-xs st-del">删</button>
          </div>
        </div>
        ${paramFields}
      </div>`;
    })
    .join("");

  const sampleInit = {};
  const sampleDefaults = {
    store_keyword: "朝阳店",
    uid: "12345678",
    money: "20",
    remark: "断电补偿",
    coupon_name: "10元网费赠送券",
    coupon_keyword: "10元网费",
    quantity: "2",
    target_level: "黄金会员",
  };
  [...(flow.required_fields || []), ...(flow.optional_fields || [])].forEach((f) => {
    sampleInit[f.name] = sampleDefaults[f.name] || (f.name.includes("phone") ? "13812345678" : "A10086");
  });

  panel.innerHTML = `
    <div class="card-header">
      <div>
        <h2>编辑操作流：${esc(flow.title || flow.name)}</h2>
        <p class="muted">修改后点击右上角“保存配置”立即注册进业务大脑，也可直接在下方试跑</p>
      </div>
      <div class="item-card-actions">
        <label class="check-inline">
          <input type="checkbox" id="feEnabled" ${flow.enabled ? "checked" : ""} />
          <span>启用</span>
        </label>
        <button class="btn btn-secondary btn-sm" id="btnDeleteFlow">删除此操作流</button>
      </div>
    </div>

    <div class="form-stack">
      <div class="field-row-3">
        <label class="field">
          <span>动作 ID（英文唯一标识）</span>
          <input type="text" id="feName" value="${esc(flow.name)}" />
        </label>
        <label class="field">
          <span>中文显示名称</span>
          <input type="text" id="feTitle" value="${esc(flow.title)}" />
        </label>
        <label class="field">
          <span>风险等级</span>
          <select id="feRisk">
            <option value="read" ${flow.risk_level === "read" ? "selected" : ""}>只读查询 (read)</option>
            <option value="write" ${flow.risk_level === "write" ? "selected" : ""}>写操作/修改提交 (write)</option>
          </select>
        </label>
      </div>

      <label class="field">
        <span>给大模型看的触发描述（描述什么客户意图该调用本流程）</span>
        <input type="text" id="feDesc" value="${esc(flow.description)}" />
      </label>

      <div class="field-row-2">
        <label class="field">
          <span>必填提取字段（格式：字段名:中文名，逗号分隔）</span>
          <input type="text" id="feReqFields" value="${esc(reqStr)}" placeholder="order_no:订单号, phone:手机号" />
        </label>
        <label class="field">
          <span>选填提取字段（格式：字段名:中文名，逗号分隔）</span>
          <input type="text" id="feOptFields" value="${esc(optStr)}" placeholder="remark:备注" />
        </label>
      </div>

      <div class="card-header compact mt-8">
        <h3>执行步骤编排（按顺序执行）</h3>
        <button type="button" class="btn btn-primary btn-sm" id="btnAddStep">+ 添加步骤</button>
      </div>
      <div class="stack-12" id="stepsContainer">${stepsHtml || '<div class="empty-state">暂无步骤，点击“+ 添加步骤”</div>'}</div>

      <label class="field mt-8">
        <span>执行结果汇总模板（支持 {{客户字段}} 与 {{extract_text保存的变量}}）</span>
        <input type="text" id="feSummaryTpl" value="${esc(flow.summary_template)}" placeholder="订单 {{order_no}} 当前状态：{{status_text}}" />
      </label>

      <div class="item-card mt-8">
        <div class="item-card-head">
          <strong>操作流试跑测试</strong>
          <div class="item-card-actions">
            <button type="button" class="btn btn-secondary btn-sm" id="btnDryRunFlow">干跑步骤预览（不启浏览器）</button>
            <button type="button" class="btn btn-primary btn-sm" id="btnRealRunFlow">真实 Playwright 试跑</button>
          </div>
        </div>
        <label class="field">
          <span>测试字段 JSON</span>
          <input type="text" id="feSampleJson" value="${esc(JSON.stringify(sampleInit))}" />
        </label>
        <pre id="feTestOutput" class="code-box hidden"></pre>
      </div>
    </div>
  `;

  const parseFieldsStr = (str) =>
    str
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean)
      .map((item) => {
        const [n, l] = item.split(/[:：]/);
        return { name: (n || "").trim(), label: (l || n || "").trim() };
      })
      .filter((f) => f.name);

  panel.querySelector("#feEnabled").addEventListener("change", (e) => {
    flow.enabled = e.target.checked;
    renderActionFlows();
  });
  panel.querySelector("#feName").addEventListener("input", (e) => (flow.name = e.target.value));
  panel.querySelector("#feTitle").addEventListener("input", (e) => (flow.title = e.target.value));
  panel.querySelector("#feRisk").addEventListener("change", (e) => {
    flow.risk_level = e.target.value;
    renderActionFlows();
  });
  panel.querySelector("#feDesc").addEventListener("input", (e) => (flow.description = e.target.value));
  panel.querySelector("#feReqFields").addEventListener("change", (e) => (flow.required_fields = parseFieldsStr(e.target.value)));
  panel.querySelector("#feOptFields").addEventListener("change", (e) => (flow.optional_fields = parseFieldsStr(e.target.value)));
  panel.querySelector("#feSummaryTpl").addEventListener("input", (e) => (flow.summary_template = e.target.value));

  panel.querySelector("#btnDeleteFlow").addEventListener("click", () => {
    state.actionFlows.flows.splice(state.selectedFlowIdx, 1);
    state.selectedFlowIdx = Math.max(0, state.selectedFlowIdx - 1);
    renderActionFlows();
  });

  panel.querySelector("#btnAddStep").addEventListener("click", () => {
    flow.steps.push({
      type: "click",
      label: "新步骤",
      url: "",
      selector: "",
      value: "",
      key: "Enter",
      timeout_ms: 10000,
      ms: 1000,
      save_as: "",
      is_final_submit: false,
    });
    renderFlowEditor();
  });

  panel.querySelectorAll(".step-card").forEach((card) => {
    const idx = Number(card.dataset.stepIdx);
    const st = flow.steps[idx];
    card.querySelector(".st-type").addEventListener("change", (e) => {
      st.type = e.target.value;
      renderFlowEditor();
    });
    card.querySelector(".st-label").addEventListener("input", (e) => (st.label = e.target.value));
    card.querySelector(".st-url")?.addEventListener("input", (e) => (st.url = e.target.value));
    card.querySelector(".st-selector")?.addEventListener("input", (e) => (st.selector = e.target.value));
    card.querySelector(".st-value")?.addEventListener("input", (e) => (st.value = e.target.value));
    card.querySelector(".st-default")?.addEventListener("input", (e) => (st.default_value = e.target.value));
    card.querySelector(".st-final")?.addEventListener("change", (e) => (st.is_final_submit = e.target.checked));
    card.querySelector(".st-dialog")?.addEventListener("change", (e) => (st.accept_dialog = e.target.checked));
    card.querySelector(".st-key")?.addEventListener("input", (e) => (st.key = e.target.value));
    card.querySelector(".st-timeout")?.addEventListener("input", (e) => (st.timeout_ms = Number(e.target.value)));
    card.querySelector(".st-ms")?.addEventListener("input", (e) => (st.ms = Number(e.target.value)));
    card.querySelector(".st-saveas")?.addEventListener("input", (e) => (st.save_as = e.target.value));

    card.querySelector(".st-up").addEventListener("click", () => {
      if (idx > 0) {
        [flow.steps[idx - 1], flow.steps[idx]] = [flow.steps[idx], flow.steps[idx - 1]];
        renderFlowEditor();
      }
    });
    card.querySelector(".st-down").addEventListener("click", () => {
      if (idx < flow.steps.length - 1) {
        [flow.steps[idx + 1], flow.steps[idx]] = [flow.steps[idx], flow.steps[idx + 1]];
        renderFlowEditor();
      }
    });
    card.querySelector(".st-del").addEventListener("click", () => {
      flow.steps.splice(idx, 1);
      renderFlowEditor();
    });
  });

  const runPreview = async (runBrowser) => {
    const outEl = panel.querySelector("#feTestOutput");
    outEl.classList.remove("hidden");
    outEl.textContent = runBrowser ? "正在启动 Playwright 执行浏览器步骤..." : "正在生成步骤预览...";
    try {
      const sample = JSON.parse(panel.querySelector("#feSampleJson").value || "{}");
      const res = await api("/api/action-flows/preview", {
        method: "POST",
        body: JSON.stringify({ flow, sample_fields: sample, run_browser: runBrowser }),
      });
      outEl.textContent = JSON.stringify(res, null, 2);
    } catch (err) {
      outEl.textContent = `执行出错：${err.message}`;
    }
  };
  panel.querySelector("#btnDryRunFlow").addEventListener("click", () => runPreview(false));
  panel.querySelector("#btnRealRunFlow").addEventListener("click", () => runPreview(true));
}

async function saveActionFlows() {
  const d = state.actionFlows;
  d.web_actions.base_url = document.getElementById("waBaseUrl").value.trim() || "http://8.156.41.136:8445";
  const skipEl = document.getElementById("waShadowSkipBrowser");
  if (skipEl) d.web_actions.shadow_skip_web_browser = skipEl.checked;
  d.web_actions.dry_run_writes = document.getElementById("waDryRunWrites").checked;
  d.web_actions.headless = document.getElementById("waHeadless").checked;
  d.web_actions.action_timeout_ms = Number(document.getElementById("waTimeoutMs").value) || 20000;
  d.web_actions.login_expired_url_keywords = document
    .getElementById("waLoginKeywords")
    .value.split(/[,，]/)
    .map((x) => x.trim())
    .filter(Boolean);

  await api("/api/action-flows", {
    method: "PUT",
    body: JSON.stringify({ flows: d.flows, web_actions: d.web_actions }),
  });
  showToast("Web 操作流已保存并注册生效");
}

/* ---------------- TAB 3.5: Store Catalog, Aliases & Disambiguation ---------------- */
async function loadStoreAliases() {
  const [aliases, catalog] = await Promise.all([api("/api/store-aliases"), api("/api/store-catalog")]);
  state.storeAliases = aliases;
  state.storeCatalog = catalog;
  if (state.selectedChainIdx >= (catalog.chains || []).length) {
    state.selectedChainIdx = Math.max(0, (catalog.chains || []).length - 1);
  }
  renderStoreCatalog();
  renderStoreAliases();
}

function renderStoreCatalog() {
  const cat = state.storeCatalog;
  if (!cat) return;
  document.getElementById("catMinScore").value = cat.fuzzy_min_score;
  document.getElementById("catMinScoreVal").textContent = Number(cat.fuzzy_min_score).toFixed(2);
  document.getElementById("catMargin").value = cat.fuzzy_margin;
  document.getElementById("catMarginVal").textContent = Number(cat.fuzzy_margin).toFixed(2);
  document.getElementById("catPreferActiveSrv").checked = cat.prefer_active_server !== false;
  document.getElementById("catUseLlmTie").checked = !!cat.use_llm_tiebreaker;

  const listEl = document.getElementById("chainList");
  const chains = cat.chains || [];
  if (!chains.length) {
    listEl.innerHTML = `<div class="muted small">暂无连锁清单，点“+ 新建”</div>`;
  } else {
    listEl.innerHTML = chains
      .map((c, i) => {
        const enabledCnt = (c.stores || []).filter((s) => s.enabled).length;
        return `
        <div class="flow-list-item ${i === state.selectedChainIdx ? "active" : ""}" data-chain-idx="${i}">
          <strong>${esc(c.name || c.id)}</strong>
          <div class="muted small">群匹配: ${esc((c.group_patterns || []).join(", ") || "未绑定")} · ${enabledCnt}/${(c.stores || []).length} 店启用</div>
        </div>`;
      })
      .join("");
    listEl.querySelectorAll(".flow-list-item").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedChainIdx = Number(el.dataset.chainIdx);
        renderStoreCatalog();
      });
    });
  }
  renderChainEditor();
}

function computeServerStats(stores) {
  const bySrv = {};
  (stores || []).forEach((s) => {
    const sid = (s.server_id || "").trim() || "未填写";
    if (!bySrv[sid]) bySrv[sid] = { server_id: sid, total: 0, enabled: 0, online: 0, offline: 0 };
    bySrv[sid].total++;
    if (s.enabled) {
      bySrv[sid].enabled++;
      if (s.is_online === true) bySrv[sid].online++;
      else if (s.is_online === false) bySrv[sid].offline++;
    }
  });
  const list = Object.values(bySrv).sort((a, b) => (b.online - a.online) || (b.enabled - a.enabled));
  let dominant = "";
  if (list.length && list[0].online > 0 && (list.length === 1 || list[0].online > list[1].online)) {
    dominant = list[0].server_id;
  }
  return { dominant, list };
}

function renderChainEditor() {
  const panel = document.getElementById("chainEditorPanel");
  const chain = (state.storeCatalog?.chains || [])[state.selectedChainIdx];
  if (!chain) {
    panel.innerHTML = `<div class="empty-state">点击左侧“+ 新建”创建一个连锁门店清单</div>`;
    return;
  }

  const srvSummary = computeServerStats(chain.stores || []);
  const srvPillsHtml = srvSummary.list.length
    ? srvSummary.list
        .map((s) => {
          const isDom = srvSummary.dominant && s.server_id === srvSummary.dominant;
          return `<span class="pill ${isDom ? "pill-green" : "pill-gray"}">${isDom ? "★ 活跃主服 " : "服 "}${esc(
            s.server_id
          )}: ${s.online}/${s.enabled} 在线</span>`;
        })
        .join("")
    : `<span class="muted small">暂无服务器统计</span>`;

  const rowsHtml = (chain.stores || [])
    .map((st, idx) => {
      const onBadge =
        st.is_online === true
          ? `<button type="button" class="pill pill-green cs-online-btn" style="border:none;cursor:pointer;" title="点击切换在线状态">在线</button>`
          : st.is_online === false
          ? `<button type="button" class="pill pill-gray cs-online-btn" style="border:none;cursor:pointer;" title="点击切换在线状态">离线</button>`
          : `<button type="button" class="pill pill-amber cs-online-btn" style="border:none;cursor:pointer;" title="点击切换在线状态">未知</button>`;
      return `
    <tr data-st-idx="${idx}">
      <td><input type="checkbox" class="cs-enabled" ${st.enabled ? "checked" : ""} /></td>
      <td>${onBadge}</td>
      <td><input type="text" class="cs-srv" value="${esc(st.server_id)}" style="width:58px;padding:4px 5px;border:1px solid #cbd5e1;border-radius:5px;" /></td>
      <td><input type="text" class="cs-mid" value="${esc(st.mch_id)}" style="width:62px;padding:4px 5px;border:1px solid #cbd5e1;border-radius:5px;" /></td>
      <td><input type="text" class="cs-name" value="${esc(st.name)}" style="width:120px;padding:4px 5px;border:1px solid #cbd5e1;border-radius:5px;" /></td>
      <td><input type="text" class="cs-city" value="${esc(st.city)}" style="width:48px;padding:4px 5px;border:1px solid #cbd5e1;border-radius:5px;" /></td>
      <td><input type="text" class="cs-alias" value="${esc((st.aliases || []).join(", "))}" placeholder="俗称" style="width:92px;padding:4px 5px;border:1px solid #cbd5e1;border-radius:5px;" /></td>
      <td><button type="button" class="btn btn-secondary btn-xs cs-del">删</button></td>
    </tr>`;
    })
    .join("");

  panel.innerHTML = `
    <div class="card-header compact">
      <h3>编辑连锁：${esc(chain.name || chain.id)}</h3>
      <div class="item-card-actions">
        <a class="btn btn-secondary btn-sm" href="/api/store-catalog/export/${encodeURIComponent(chain.id)}" target="_blank">导出 CSV</a>
        <button type="button" class="btn btn-secondary btn-sm" id="btnDelChain">删除连锁</button>
      </div>
    </div>

    <div class="form-stack">
      <div class="field-row-4">
        <label class="field"><span>连锁 ID</span><input type="text" id="ceId" value="${esc(chain.id)}" /></label>
        <label class="field"><span>连锁名称</span><input type="text" id="ceName" value="${esc(chain.name)}" /></label>
        <label class="field"><span>品牌前缀（可选）</span><input type="text" id="ceBrand" value="${esc(chain.brand)}" placeholder="如 BE电竞" /></label>
        <label class="field"><span>默认城市</span><input type="text" id="ceCity" value="${esc(chain.city)}" placeholder="如 深圳" /></label>
      </div>

      <label class="field">
        <span>绑定的企微群关键词 / 正则（逗号分隔，连锁大群与单独拉的单店群均可绑到同一清单）</span>
        <input type="text" id="ceGroups" value="${esc((chain.group_patterns || []).join(", "))}" placeholder="BE电竞, 双子星电竞" />
      </label>

      <div class="item-card">
        <div class="item-card-head">
          <strong>导入 / 从银杏网页版一键拉取门店</strong>
          <div class="item-card-actions">
            <button type="button" class="btn btn-primary btn-xs" id="btnFetchYinxing">从银杏网页版拉取并追加</button>
            <button type="button" class="btn btn-secondary btn-xs" id="btnTogglePasteImport">粘贴 CSV / Excel / JSON 导入</button>
          </div>
        </div>
        <div class="field-row-2">
          <label class="field">
            <span>导入/拉取筛选关键词（空格分词，如 BE电竞）</span>
            <input type="text" id="ceFilterKw" value="${esc(chain.brand || "")}" placeholder="留空则导入全部" />
          </label>
          <label class="field">
            <span>限定服务器ID（可选）</span>
            <input type="text" id="ceFilterSid" placeholder="如 36294" />
          </label>
        </div>
        <div id="cePasteBox" class="form-stack hidden">
          <textarea id="cePasteRaw" rows="4" placeholder="支持直接粘贴 Excel 多列（服务器ID 商户ID 网吧名称 城市 俗称）、CSV，或银杏 /api/account/stores 与 wblist.json 的 JSON"></textarea>
          <div class="item-card-actions">
            <button type="button" class="btn btn-primary btn-sm" id="btnDoPasteImport">解析并追加到下方门店表</button>
          </div>
        </div>
      </div>

      <div class="item-card">
        <div class="item-card-head">
          <div class="status-pill-row">${srvPillsHtml}</div>
          <div class="item-card-actions">
            <button type="button" class="btn btn-primary btn-xs" id="btnCheckChainOnline">检测本连锁在线状态</button>
            <button type="button" class="btn btn-secondary btn-xs" id="btnDisableOldServers" ${srvSummary.dominant && srvSummary.list.length > 1 ? "" : "disabled"}>一键停用非主服旧店</button>
          </div>
        </div>
        <div class="muted small">切换过服务器的连锁存在多个 server_id：在线门店最多的自动标为「★ 活跃主服」，跨服同名冲突时自动优先主服与在线门店</div>
      </div>

      <div class="card-header compact">
        <h3>门店列表（${(chain.stores || []).length} 家，取消勾选可停用旧商户）</h3>
        <button type="button" class="btn btn-secondary btn-sm" id="btnAddCatalogStore">+ 手动添加门店</button>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr><th>启用</th><th>在线</th><th>服务器</th><th>商户ID</th><th>网吧名称</th><th>城市</th><th>俗称</th><th>操作</th></tr>
          </thead>
          <tbody id="ceStoresBody">${rowsHtml || '<tr><td colspan="8" class="empty-state">暂无门店，请从上方拉取、粘贴导入或手动添加</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;

  panel.querySelector("#ceId").addEventListener("input", (e) => (chain.id = e.target.value));
  panel.querySelector("#ceName").addEventListener("input", (e) => (chain.name = e.target.value));
  panel.querySelector("#ceBrand").addEventListener("input", (e) => (chain.brand = e.target.value));
  panel.querySelector("#ceCity").addEventListener("input", (e) => (chain.city = e.target.value));
  panel.querySelector("#ceGroups").addEventListener("input", (e) => {
    chain.group_patterns = e.target.value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
  });
  panel.querySelector("#btnDelChain").addEventListener("click", () => {
    state.storeCatalog.chains.splice(state.selectedChainIdx, 1);
    state.selectedChainIdx = Math.max(0, state.selectedChainIdx - 1);
    renderStoreCatalog();
  });

  const mergeStores = (incoming) => {
    const existing = new Map((chain.stores || []).map((s) => [`${s.server_id}:${s.mch_id}`, s]));
    let added = 0;
    incoming.forEach((s) => {
      const k = `${s.server_id}:${s.mch_id}`;
      if (!existing.has(k)) {
        chain.stores.push(s);
        existing.set(k, s);
        added++;
      }
    });
    renderStoreCatalog();
    showToast(`解析到 ${incoming.length} 家门店，新增 ${added} 家（点击右上角“保存配置”落盘）`);
  };

  panel.querySelector("#btnTogglePasteImport").addEventListener("click", () => {
    panel.querySelector("#cePasteBox").classList.toggle("hidden");
  });
  panel.querySelector("#btnDoPasteImport").addEventListener("click", async () => {
    try {
      const res = await api("/api/store-catalog/import", {
        method: "POST",
        body: JSON.stringify({
          raw_text: panel.querySelector("#cePasteRaw").value,
          filter_keyword: panel.querySelector("#ceFilterKw").value,
          filter_server_id: panel.querySelector("#ceFilterSid").value,
        }),
      });
      mergeStores(res.stores || []);
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  panel.querySelector("#btnFetchYinxing").addEventListener("click", async () => {
    showToast("正在通过已登录的浏览器会话拉取银杏门店...", "ok");
    try {
      const res = await api("/api/store-catalog/fetch-yinxing", {
        method: "POST",
        body: JSON.stringify({
          filter_keyword: panel.querySelector("#ceFilterKw").value,
          filter_server_id: panel.querySelector("#ceFilterSid").value,
        }),
      });
      if (!res.ok) {
        showToast(res.reason || "拉取失败", "err");
        return;
      }
      mergeStores(res.stores || []);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  panel.querySelector("#btnCheckChainOnline").addEventListener("click", async () => {
    showToast("正在通过银杏接口检测本连锁各门店在线状态...", "ok");
    try {
      const res = await api("/api/store-catalog/check-online", {
        method: "POST",
        body: JSON.stringify({ stores: chain.stores }),
      });
      if (!res.ok) {
        showToast(res.reason || "在线检测失败", "err");
        return;
      }
      chain.stores = res.stores || chain.stores;
      renderStoreCatalog();
      showToast(
        res.dominant_server_id
          ? `检测完成！当前活跃主服：${res.dominant_server_id}（点击右上角“保存配置”落盘）`
          : "在线检测完成（点击右上角“保存配置”落盘）"
      );
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  panel.querySelector("#btnDisableOldServers").addEventListener("click", () => {
    const dom = srvSummary.dominant;
    if (!dom) return;
    let disabled = 0;
    (chain.stores || []).forEach((s) => {
      if ((s.server_id || "").trim() !== dom && s.enabled) {
        s.enabled = false;
        disabled++;
      }
    });
    renderStoreCatalog();
    showToast(`已停用 ${disabled} 家非主服(${dom})旧门店，点击右上角“保存配置”生效`);
  });

  panel.querySelector("#btnAddCatalogStore").addEventListener("click", () => {
    chain.stores.push({ server_id: "", mch_id: "", name: "", city: chain.city || "", aliases: [], enabled: true, is_online: null });
    renderChainEditor();
  });

  panel.querySelectorAll("#ceStoresBody tr[data-st-idx]").forEach((tr) => {
    const idx = Number(tr.dataset.stIdx);
    const st = chain.stores[idx];
    tr.querySelector(".cs-enabled").addEventListener("change", (e) => {
      st.enabled = e.target.checked;
      renderStoreCatalog();
    });
    tr.querySelector(".cs-online-btn").addEventListener("click", () => {
      st.is_online = st.is_online === true ? false : st.is_online === false ? null : true;
      renderStoreCatalog();
    });
    tr.querySelector(".cs-srv").addEventListener("input", (e) => (st.server_id = e.target.value));
    tr.querySelector(".cs-mid").addEventListener("input", (e) => (st.mch_id = e.target.value));
    tr.querySelector(".cs-name").addEventListener("input", (e) => (st.name = e.target.value));
    tr.querySelector(".cs-city").addEventListener("input", (e) => (st.city = e.target.value));
    tr.querySelector(".cs-alias").addEventListener("input", (e) => {
      st.aliases = e.target.value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
    });
    tr.querySelector(".cs-del").addEventListener("click", () => {
      chain.stores.splice(idx, 1);
      renderStoreCatalog();
    });
  });
}

function applyCatPreset(key) {
  const map = {
    be_nanling: {
      group: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞（南岭汇佳店）客服 @微信",
      text: "28535195补20停车费",
    },
    be_pinyin: {
      group: "【VIP】【深圳BE电竞】售后群",
      sender: "BE电竞吉羊店小客服 @微信",
      text: "28985883补10网费",
    },
    xm_lyh: {
      group: "【VIP】【深圳星美电竞】售后群",
      sender: "岭悦",
      text: "25688959，25688962，25688961，25688963各补17电脑重启",
    },
    single_szx: {
      group: "【VIP】[银杏Plus]双子星电竞",
      sender: "小u郁 @微信",
      text: "出红奖励20",
    },
    single_override: {
      group: "【VIP】[银杏Plus]双子星电竞",
      sender: "小u郁 @微信",
      text: "29740932 二店补20",
    },
  };
  const p = map[key];
  if (!p) return;
  document.getElementById("catTestGroup").value = p.group;
  document.getElementById("catTestSender").value = p.sender;
  document.getElementById("catTestText").value = p.text;
}

async function runCatTest() {
  const box = document.getElementById("catTestResult");
  try {
    const res = await api("/api/store-catalog/test", {
      method: "POST",
      body: JSON.stringify({
        session_name: document.getElementById("catTestGroup").value,
        sender_name: document.getElementById("catTestSender").value,
        text: document.getElementById("catTestText").value,
      }),
    });
    const badgeMap = {
      matched: ["连锁内模糊唯一命中", "pill-green"],
      ambiguous: ["得分接近 · 走大模型兜底/转人工", "pill-red"],
      not_found: ["未命中门店", "pill-amber"],
      no_chain_bound: ["该群未绑定连锁清单", "pill-gray"],
    };
    const [bTxt, bCls] = badgeMap[res.status] || [res.status, "pill-gray"];
    box.innerHTML = `
      <div class="status-pill-row">
        <span class="pill ${bCls}">${esc(bTxt)}</span>
        ${res.chain_name ? `<span class="pill pill-blue">所属连锁: ${esc(res.chain_name)}</span>` : ""}
        ${res.dominant_server_id ? `<span class="pill pill-green">活跃主服: ${esc(res.dominant_server_id)}</span>` : ""}
        <span class="pill pill-amber">线索来源: ${esc(res.source)} (词: ${esc(res.query || "-")})</span>
        ${res.selected ? `<span class="pill pill-green">精确命中: ${esc(res.selected.name)} (服${esc(res.selected.server_id)} / 商${esc(res.selected.mch_id)})</span>` : ""}
      </div>
      <div class="small"><strong>判定说明：</strong>${esc(res.reason)}</div>
      ${res.candidates && res.candidates.length ? `<pre class="code-box">${esc(JSON.stringify(res.candidates, null, 2))}</pre>` : ""}
    `;
  } catch (err) {
    box.innerHTML = `<div class="empty-state" style="color:#dc2626">${esc(err.message)}</div>`;
  }
}

function renderStoreAliases() {
  const d = state.storeAliases;
  document.getElementById("stPreferOnline").checked = !!d.disambiguation.prefer_single_online_store;
  document.getElementById("stEscalateAmbig").checked = !!d.disambiguation.escalate_on_ambiguity;

  renderTagList("ignoreSenderTags", d.ignore_sender_patterns, true, (idx) => {
    d.ignore_sender_patterns.splice(idx, 1);
    renderStoreAliases();
  });

  const el = document.getElementById("storeAliasesContainer");
  if (!d.aliases.length) {
    el.innerHTML = `<div class="empty-state">暂无精准别名映射，遇到同名双商户（如 57548 / 71901）时点击右上角“+ 新增门店别名”绑定正确商户ID</div>`;
    return;
  }

  el.innerHTML = d.aliases
    .map(
      (a, i) => `
    <div class="item-card" data-alias-idx="${i}">
      <div class="item-card-head">
        <div class="item-card-head-left">
          <label class="switch">
            <input type="checkbox" class="al-enabled" ${a.enabled ? "checked" : ""} />
            <span class="slider"></span>
          </label>
          <strong>#${i + 1} ${esc(a.name || a.store_name || "未命名映射")}</strong>
          <span class="pill ${a.enabled ? "pill-green" : "pill-gray"}">${a.enabled ? "已生效" : "未启用"}</span>
          ${a.mch_id ? `<span class="pill pill-blue">商户ID: ${esc(a.mch_id)}</span>` : ""}
        </div>
        <button type="button" class="btn btn-secondary btn-xs al-del">删除</button>
      </div>
      <div class="field-row-4">
        <label class="field">
          <span>规则名称</span>
          <input type="text" class="al-name" value="${esc(a.name)}" placeholder="BE电竞南岭汇佳店" />
        </label>
        <label class="field">
          <span>限定群名包含（可选）</span>
          <input type="text" class="al-group" value="${esc(a.match_group)}" placeholder="BE电竞" />
        </label>
        <label class="field">
          <span>精确商户ID (mch_id)*</span>
          <input type="text" class="al-mch" value="${esc(a.mch_id)}" placeholder="71901" />
        </label>
        <label class="field">
          <span>服务器ID（可选）</span>
          <input type="text" class="al-srv" value="${esc(a.server_id)}" placeholder="36294" />
        </label>
      </div>
      <div class="field-row-2">
        <label class="field">
          <span>命中关键词（连锁店填分店词，单店整群直绑可留空）</span>
          <input type="text" class="al-kws" value="${esc((a.match_keywords || []).join(", "))}" placeholder="南岭汇佳, 南岭店（单店可留空）" />
        </label>
        <label class="field">
          <span>银杏网吧标准名 / 备注</span>
          <input type="text" class="al-store" value="${esc(a.store_name)}" placeholder="BE电竞南岭店" />
        </label>
      </div>
    </div>`
    )
    .join("");

  el.querySelectorAll(".item-card").forEach((card) => {
    const idx = Number(card.dataset.aliasIdx);
    const a = state.storeAliases.aliases[idx];
    card.querySelector(".al-enabled").addEventListener("change", (e) => {
      a.enabled = e.target.checked;
      renderStoreAliases();
    });
    card.querySelector(".al-name").addEventListener("input", (e) => (a.name = e.target.value));
    card.querySelector(".al-group").addEventListener("input", (e) => (a.match_group = e.target.value));
    card.querySelector(".al-mch").addEventListener("input", (e) => (a.mch_id = e.target.value));
    card.querySelector(".al-srv").addEventListener("input", (e) => (a.server_id = e.target.value));
    card.querySelector(".al-store").addEventListener("input", (e) => (a.store_name = e.target.value));
    card.querySelector(".al-kws").addEventListener("input", (e) => {
      a.match_keywords = e.target.value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
    });
    card.querySelector(".al-del").addEventListener("click", () => {
      state.storeAliases.aliases.splice(idx, 1);
      renderStoreAliases();
    });
  });
}

async function saveStoreAliases() {
  const d = state.storeAliases;
  d.disambiguation.prefer_single_online_store = document.getElementById("stPreferOnline").checked;
  d.disambiguation.escalate_on_ambiguity = document.getElementById("stEscalateAmbig").checked;

  const cat = state.storeCatalog;
  cat.fuzzy_min_score = Number(document.getElementById("catMinScore").value);
  cat.fuzzy_margin = Number(document.getElementById("catMargin").value);
  cat.prefer_active_server = document.getElementById("catPreferActiveSrv").checked;
  cat.use_llm_tiebreaker = document.getElementById("catUseLlmTie").checked;

  await Promise.all([
    api("/api/store-aliases", { method: "PUT", body: JSON.stringify(d) }),
    api("/api/store-catalog", { method: "PUT", body: JSON.stringify(cat) }),
  ]);
  showToast("连锁门店清单与识别别名配置已保存并生效");
}

/* ---------------- TAB 4: Whitelist & ROI ---------------- */
async function loadWhitelistRoi() {
  state.whitelistRoi = await api("/api/whitelist-roi");
  const wl = state.whitelistRoi.whitelist;
  document.getElementById("wlDirectExact").value = (wl.direct.exact || []).join("\n");
  document.getElementById("wlDirectRegex").value = (wl.direct.regex || []).join("\n");
  document.getElementById("wlGroupExact").value = (wl.group.exact || []).join("\n");
  document.getElementById("wlGroupRegex").value = (wl.group.regex || []).join("\n");

  const sel = state.whitelistRoi.uia_selectors || {};
  const rois = sel.rois || {};
  document.querySelectorAll("[data-roi]").forEach((inp) => {
    const arr = rois[inp.dataset.roi] || [0, 0, 1, 1];
    inp.value = arr[Number(inp.dataset.idx)];
  });
  document.querySelectorAll("[data-point]").forEach((inp) => {
    const arr = rois[inp.dataset.point] || [0.55, 0.85];
    inp.value = arr[Number(inp.dataset.idx)];
  });
  document.getElementById("roiOutgoingRatio").value =
    (sel.ocr_fallback && sel.ocr_fallback.outgoing_bubble_x_ratio) ?? 0.62;
  drawRoiSvg();
}

function drawRoiSvg() {
  const svg = document.getElementById("roiSvg");
  const W = 320, H = 300;
  const getQuad = (key) =>
    [0, 1, 2, 3].map((i) => Number(document.querySelector(`[data-roi="${key}"][data-idx="${i}"]`)?.value || 0));
  const pt = [0, 1].map((i) => Number(document.querySelector(`[data-point="input_box_point"][data-idx="${i}"]`)?.value || 0));
  const outRatio = Number(document.getElementById("roiOutgoingRatio").value || 0.62);

  const sl = getQuad("session_list");
  const ch = getQuad("chat_header");
  const ma = getQuad("message_area");
  const rectSvg = (q, stroke, fill, label) => {
    const x = q[0] * W, y = q[1] * H, w = Math.max(2, (q[2] - q[0]) * W), h = Math.max(2, (q[3] - q[1]) * H);
    return `<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${fill}" stroke="${stroke}" stroke-width="2" rx="3"/>
            <text x="${x + 4}" y="${y + 13}" fill="${stroke}" font-size="10" font-weight="700">${label}</text>`;
  };
  const splitX = (ma[0] + (ma[2] - ma[0]) * outRatio) * W;

  svg.innerHTML = `
    <rect x="0" y="0" width="${W}" height="${H}" fill="#0f172a"/>
    <rect x="0" y="0" width="${W * 0.06}" height="${H}" fill="#1e293b"/>
    ${rectSvg(sl, "#4ade80", "rgba(74,222,128,0.12)", "会话列表")}
    ${rectSvg(ch, "#60a5fa", "rgba(96,165,250,0.12)", "标题栏")}
    ${rectSvg(ma, "#c084fc", "rgba(192,132,252,0.10)", "消息区")}
    <line x1="${splitX}" y1="${ma[1] * H}" x2="${splitX}" y2="${ma[3] * H}" stroke="#fbbf24" stroke-dasharray="4 3" stroke-width="1.5"/>
    <text x="${splitX - 38}" y="${ma[3] * H - 6}" fill="#fbbf24" font-size="9">己方气泡线</text>
    <circle cx="${pt[0] * W}" cy="${pt[1] * H}" r="6" fill="rgba(248,113,113,0.35)" stroke="#f87171" stroke-width="2"/>
    <text x="${pt[0] * W + 9}" y="${pt[1] * H + 4}" fill="#fca5a5" font-size="10">输入框点击点</text>
  `;
}

async function saveWhitelistRoi() {
  const splitLines = (id) =>
    document
      .getElementById(id)
      .value.split("\n")
      .map((s) => s.trim())
      .filter(Boolean);

  const wl = state.whitelistRoi.whitelist;
  wl.direct.exact = splitLines("wlDirectExact");
  wl.direct.regex = splitLines("wlDirectRegex");
  wl.group.exact = splitLines("wlGroupExact");
  wl.group.regex = splitLines("wlGroupRegex");

  const sel = state.whitelistRoi.uia_selectors || {};
  sel.rois = sel.rois || {};
  ["session_list", "chat_header", "message_area"].forEach((k) => {
    sel.rois[k] = [0, 1, 2, 3].map((i) => Number(document.querySelector(`[data-roi="${k}"][data-idx="${i}"]`).value));
  });
  sel.rois.input_box_point = [0, 1].map((i) =>
    Number(document.querySelector(`[data-point="input_box_point"][data-idx="${i}"]`).value)
  );
  sel.ocr_fallback = sel.ocr_fallback || {};
  sel.ocr_fallback.outgoing_bubble_x_ratio = Number(document.getElementById("roiOutgoingRatio").value || 0.62);

  await api("/api/whitelist-roi", {
    method: "PUT",
    body: JSON.stringify({ whitelist: wl, uia_selectors: sel }),
  });
  showToast("白名单与企微 ROI 坐标已保存");
}

/* ---------------- TAB 5: LLM Providers ---------------- */
const DOMESTIC_PROVIDER_PRESETS = {
  deepseek: {
    name: "deepseek-backup",
    label: "DeepSeek 深度求索",
    protocol: "openai_compatible",
    base_url: "https://api.deepseek.com/v1",
    model: "deepseek-chat",
    models: ["deepseek-chat", "deepseek-reasoner"],
    api_key_env_var: "DEEPSEEK_API_KEY",
    supports_vision: false,
  },
  qwen: {
    name: "qwen-backup",
    label: "阿里通义千问 (百炼/DashScope)",
    protocol: "openai_compatible",
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    model: "qwen-plus",
    models: ["qwen-plus", "qwen-turbo", "qwen-max", "qwen-vl-max", "qwen2.5-vl-72b-instruct"],
    api_key_env_var: "DASHSCOPE_API_KEY",
    supports_vision: false,
  },
  zhipu: {
    name: "zhipu-backup",
    label: "智谱清言 BigModel (GLM)",
    protocol: "openai_compatible",
    base_url: "https://open.bigmodel.cn/api/paas/v4",
    model: "glm-4-flash",
    models: ["glm-4-flash", "glm-4-plus", "glm-4-air", "glm-4v-flash", "glm-4v-plus"],
    api_key_env_var: "ZHIPU_API_KEY",
    supports_vision: false,
  },
  kimi: {
    name: "kimi-moonshot",
    label: "月之暗面 Kimi (Moonshot)",
    protocol: "openai_compatible",
    base_url: "https://api.moonshot.cn/v1",
    model: "moonshot-v1-8k",
    models: ["moonshot-v1-8k", "moonshot-v1-32k", "kimi-k2-0905-preview", "moonshot-v1-8k-vision-preview"],
    api_key_env_var: "MOONSHOT_API_KEY",
    supports_vision: false,
  },
  doubao: {
    name: "doubao-ark",
    label: "字节豆包 (火山方舟 Ark)",
    protocol: "openai_compatible",
    base_url: "https://ark.cn-beijing.volces.com/api/v3",
    model: "doubao-1-5-pro-32k-250115",
    models: ["doubao-1-5-pro-32k-250115", "doubao-1-5-lite-32k-250115", "doubao-1-5-vision-pro-32k-250115"],
    api_key_env_var: "ARK_API_KEY",
    supports_vision: false,
  },
  siliconflow: {
    name: "siliconflow",
    label: "硅基流动 SiliconFlow（国内聚合）",
    protocol: "openai_compatible",
    base_url: "https://api.siliconflow.cn/v1",
    model: "deepseek-ai/DeepSeek-V3",
    models: ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1", "Qwen/Qwen2.5-72B-Instruct", "Qwen/Qwen2.5-VL-72B-Instruct"],
    api_key_env_var: "SILICONFLOW_API_KEY",
    supports_vision: false,
  },
  hunyuan: {
    name: "hunyuan-tencent",
    label: "腾讯混元 (Hunyuan)",
    protocol: "openai_compatible",
    base_url: "https://api.hunyuan.cloud.tencent.com/v1",
    model: "hunyuan-turbo",
    models: ["hunyuan-turbo", "hunyuan-turbos-latest", "hunyuan-lite", "hunyuan-vision"],
    api_key_env_var: "HUNYUAN_API_KEY",
    supports_vision: false,
  },
  qianfan: {
    name: "qianfan-ernie",
    label: "百度千帆 (文心 ERNIE)",
    protocol: "openai_compatible",
    base_url: "https://qianfan.baidubce.com/v2",
    model: "ernie-4.5-turbo-32k",
    models: ["ernie-4.5-turbo-32k", "ernie-4.0-turbo-8k", "ernie-speed-128k"],
    api_key_env_var: "QIANFAN_API_KEY",
    supports_vision: false,
  },
  minimax: {
    name: "minimax",
    label: "MiniMax 开放平台",
    protocol: "openai_compatible",
    base_url: "https://api.minimax.chat/v1",
    model: "MiniMax-Text-01",
    models: ["MiniMax-Text-01", "abab6.5s-chat"],
    api_key_env_var: "MINIMAX_API_KEY",
    supports_vision: false,
  },
  stepfun: {
    name: "stepfun",
    label: "阶跃星辰 (StepFun)",
    protocol: "openai_compatible",
    base_url: "https://api.stepfun.com/v1",
    model: "step-2-mini",
    models: ["step-2-mini", "step-1-8k", "step-1v-8k"],
    api_key_env_var: "STEPFUN_API_KEY",
    supports_vision: false,
  },
};

function findProviderPresetMeta(p) {
  const url = (p.base_url || "").toLowerCase();
  const name = (p.name || "").toLowerCase();
  return (
    Object.values(DOMESTIC_PROVIDER_PRESETS).find(
      (pr) => (pr.base_url && url.includes(new URL(pr.base_url).host)) || name.includes(pr.name.split("-")[0])
    ) || null
  );
}

function addDomesticProviderPreset(presetKey) {
  const preset = DOMESTIC_PROVIDER_PRESETS[presetKey];
  if (!preset || !state.providersData) return;
  const list = state.providersData.providers;
  const existingIdx = list.findIndex(
    (p) =>
      p.name === preset.name ||
      (p.base_url && p.base_url.toLowerCase().includes(new URL(preset.base_url).host))
  );
  if (existingIdx !== -1) {
    const existing = list[existingIdx];
    existing.enabled = true;
    renderProviders();
    const card = document.querySelector(`[data-prov-idx="${existingIdx}"]`);
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      card.querySelector(".pv-key")?.focus();
    }
    showToast(`已定位并开启「${preset.label}」，请填入 API Key 后点击右上角“保存配置”`);
    return;
  }

  const insertAt = list.findIndex((p) => p.protocol === "local_reserved");
  const newItem = {
    name: preset.name,
    protocol: preset.protocol,
    enabled: true,
    model: preset.model,
    base_url: preset.base_url,
    supports_vision: preset.supports_vision,
    temperature: 0.1,
    api_key_env_var: preset.api_key_env_var,
    has_api_key: false,
    new_api_key: "",
    ready: false,
    status: "missing_api_key",
  };
  const targetIdx = insertAt === -1 ? list.length : insertAt;
  list.splice(targetIdx, 0, newItem);
  renderProviders();
  const card = document.querySelector(`[data-prov-idx="${targetIdx}"]`);
  if (card) {
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.querySelector(".pv-key")?.focus();
  }
  showToast(`已添加「${preset.label}」，填入 API Key 后点击右上角“保存配置”即可生效`);
}

async function loadLocalLlmStatus() {
  try {
    const st = await api("/api/local-llm/status");
    state.localLlm = st;
    renderLocalLlmPanel(st);
    renderSidebarLocalStatus(st);
  } catch (err) {
    const pills = document.getElementById("localLlmStatusPills");
    if (pills) pills.innerHTML = `<span class="pill pill-red">检测本地模型失败：${esc(err.message)}</span>`;
  }
}

function renderLocalLlmPanel(st) {
  const pills = document.getElementById("localLlmStatusPills");
  const sel = document.getElementById("localModelSelect");
  if (!pills || !sel) return;

  const badgeList = [];
  if (!st.installed) {
    badgeList.push(`<span class="pill pill-red">未检测到 LM Studio</span>`);
  } else {
    badgeList.push(
      st.server_running
        ? `<span class="pill pill-green">LM Studio 服务运行中 (${esc(st.base_url)})</span>`
        : `<span class="pill pill-gray">LM Studio 服务已关闭（0 显存占用）</span>`
    );
    if (st.loaded_models && st.loaded_models.length) {
      st.loaded_models.forEach((m) => {
        badgeList.push(
          `<span class="pill pill-purple">显存已加载：${esc(m.identifier || m.model_key)}${m.vision ? " · 支持识图" : ""}${m.context_length ? ` · ctx=${m.context_length}` : ""}</span>`
        );
      });
    } else {
      badgeList.push(`<span class="pill pill-amber">显存空闲（未加载模型）</span>`);
    }
    badgeList.push(
      st.channel_enabled
        ? `<span class="pill pill-blue">控制台通道：已启用</span>`
        : `<span class="pill pill-gray">控制台通道：已关闭（自动走云端）</span>`
    );
  }
  pills.innerHTML = badgeList.join("");

  const dl = st.downloaded_models || [];
  if (!dl.length) {
    sel.innerHTML = `<option value="${esc(st.configured_model || "")}">${esc(st.configured_model || "未检测到已下载对话/识图模型")}</option>`;
  } else {
    const preferred = st.configured_model || st.recommended_model || dl[0].model_key;
    sel.innerHTML = dl
      .map(
        (m) =>
          `<option value="${esc(m.model_key)}" ${m.model_key === preferred ? "selected" : ""}>${esc(m.display_name)}${m.vision ? " [支持识图]" : ""}${m.size_gb ? ` (${m.size_gb} GB)` : ""}</option>`
      )
      .join("");
  }
}

async function doLocalLoad(moveToTop) {
  const modelKey = document.getElementById("localModelSelect")?.value || "";
  const ctxLen = Number(document.getElementById("localCtxLen")?.value || 4096);
  const ttlSec = Number(document.getElementById("localTtlSec")?.value || 0);
  showToast("正在启动 LM Studio 并将模型加载到 RX 6650 XT 显卡（首次约 5~15 秒）...", "ok");
  try {
    const res = await api("/api/local-llm/load", {
      method: "POST",
      body: JSON.stringify({
        model_key: modelKey,
        context_length: ctxLen,
        gpu: "max",
        ttl_seconds: ttlSec,
        enable_channel: true,
        move_to_top: !!moveToTop,
      }),
    });
    if (res.ok) showToast(res.message || "本地模型加载成功", "ok");
    else showToast(res.reason || "加载失败", "err");
  } catch (err) {
    showToast(err.message, "err");
  }
  await loadProviders();
  loadOverview();
}

async function doLocalUnload() {
  showToast("正在卸载显存中的本地模型 (Eject)...", "ok");
  try {
    const res = await api("/api/local-llm/unload", {
      method: "POST",
      body: JSON.stringify({ disable_channel: false }),
    });
    showToast(res.ok ? res.message : res.reason, res.ok ? "ok" : "err");
  } catch (err) {
    showToast(err.message, "err");
  }
  await loadProviders();
  loadOverview();
}

async function doLocalStop() {
  const disableCh = document.getElementById("localStopDisableChannel")
    ? document.getElementById("localStopDisableChannel").checked
    : true;
  showToast("正在释放全部显存并彻底关闭 LM Studio 服务...", "ok");
  try {
    const res = await api("/api/local-llm/stop", {
      method: "POST",
      body: JSON.stringify({ disable_channel: disableCh }),
    });
    showToast(res.ok ? res.message : res.reason, res.ok ? "ok" : "err");
  } catch (err) {
    showToast(err.message, "err");
  }
  await loadProviders();
  loadOverview();
}

async function doLocalTestVision() {
  const fileInput = document.getElementById("localVisionFile");
  const outEl = document.getElementById("localVisionResult");
  if (!fileInput || !fileInput.files || !fileInput.files.length) {
    showToast("请先选择一张会员截图或游戏截图", "err");
    return;
  }
  outEl.classList.remove("hidden");
  outEl.innerHTML = `<div class="small muted">正在缩放图片(≤1280px)并调用本地 Qwen2.5-VL-7B 识别...</div>`;
  try {
    const fd = new FormData();
    fd.append("image", fileInput.files[0]);
    fd.append("prompt", document.getElementById("localVisionPrompt").value.trim());
    const res = await fetch("/api/local-llm/test-vision", { method: "POST", body: fd });
    const data = await res.json();
    if (!data.ok) {
      outEl.innerHTML = `<div class="small" style="color:#dc2626">${esc(data.reason || "识别失败")}</div>`;
      return;
    }
    const uid = data.parsed && data.parsed.uid ? data.parsed.uid : "未识别";
    outEl.innerHTML = `
      <div class="status-pill-row">
        <span class="pill pill-green">识别成功 · 耗时 ${esc(String(data.elapsed_seconds))}s</span>
        <span class="pill pill-purple">识别到会员ID：${esc(String(uid))}</span>
        <span class="pill pill-blue">模型：${esc(data.model)}</span>
      </div>
      <pre class="code-box mt-8">${esc(JSON.stringify(data.parsed || data.raw_text, null, 2))}</pre>
    `;
  } catch (err) {
    outEl.innerHTML = `<div class="small" style="color:#dc2626">${esc(err.message)}</div>`;
  }
}

async function loadProviders() {
  state.providersData = await api("/api/providers");
  document.getElementById("provTimeout").value = state.providersData.timeout_seconds;
  document.getElementById("provRetries").value = state.providersData.max_retries_per_provider;
  renderProviders();
  loadLocalLlmStatus();
}

function renderProviders() {
  const list = state.providersData.providers;
  const el = document.getElementById("providersContainer");
  el.innerHTML = list
    .map((p, i) => {
      const isLocal = p.protocol === "local_reserved";
      const presetMeta = findProviderPresetMeta(p);
      const badge = isLocal
        ? p.enabled
          ? `<span class="pill pill-green">本地 LM Studio 已启用</span>`
          : `<span class="pill pill-gray">本地 LM Studio 已关闭（随时可启）</span>`
        : p.ready
        ? `<span class="pill pill-green">已就绪</span>`
        : p.enabled
        ? `<span class="pill pill-amber">缺 API Key (${esc(p.api_key_env_var)})</span>`
        : `<span class="pill pill-gray">已禁用</span>`;
      const domesticTag = presetMeta ? `<span class="pill pill-blue">国内直连 · ${esc(presetMeta.label)}</span>` : "";
      const datalistId = `pv-models-${i}`;
      const datalistHtml = presetMeta
        ? `<datalist id="${datalistId}">${presetMeta.models.map((m) => `<option value="${esc(m)}"></option>`).join("")}</datalist>`
        : "";
      return `
      <div class="item-card" data-prov-idx="${i}">
        <div class="item-card-head">
          <div class="item-card-head-left">
            <span class="step-num">${i + 1}</span>
            <label class="switch">
              <input type="checkbox" class="pv-enabled" ${p.enabled ? "checked" : ""} />
              <span class="slider"></span>
            </label>
            <strong>${esc(p.name)}</strong>
            ${domesticTag}
            ${badge}
          </div>
          <div class="item-card-actions">
            <button type="button" class="btn btn-secondary btn-xs pv-test">测试连通</button>
            <button type="button" class="btn btn-secondary btn-xs pv-up" ${i === 0 ? "disabled" : ""}>↑</button>
            <button type="button" class="btn btn-secondary btn-xs pv-down" ${i === list.length - 1 ? "disabled" : ""}>↓</button>
            ${!isLocal ? `<button type="button" class="btn btn-secondary btn-xs pv-del">删</button>` : ""}
          </div>
        </div>
        <div class="field-row-4">
          <label class="field">
            <span>通道名称</span>
            <input type="text" class="pv-name" value="${esc(p.name)}" />
          </label>
          <label class="field">
            <span>协议类型</span>
            <select class="pv-proto">
              <option value="gemini" ${p.protocol === "gemini" ? "selected" : ""}>Gemini 原生 (gemini)</option>
              <option value="openai_compatible" ${p.protocol === "openai_compatible" ? "selected" : ""}>OpenAI 兼容通用 (openai_compatible)</option>
              <option value="anthropic" ${p.protocol === "anthropic" ? "selected" : ""}>Anthropic Claude (anthropic)</option>
              <option value="local_reserved" ${p.protocol === "local_reserved" ? "selected" : ""}>本地预留通道 (local_reserved)</option>
            </select>
          </label>
          <label class="field">
            <span>模型名 (model${presetMeta ? "，可下拉切换" : ""})</span>
            <input type="text" class="pv-model" value="${esc(p.model)}" ${presetMeta ? `list="${datalistId}"` : ""} />
            ${datalistHtml}
          </label>
          <label class="field">
            <span>API Key（${isLocal ? "本地预留通道无需填写" : p.has_api_key ? "已配置，留空保持不变" : "填入后写入 .env"}）</span>
            <input type="password" class="pv-key" placeholder="${isLocal ? "本地通道无需 Key" : "sk-..."}" ${isLocal ? "disabled" : ""} />
          </label>
        </div>
        <div class="field-row-3">
          <label class="field">
            <span>Base URL（Gemini 默认可留空）</span>
            <input type="text" class="pv-url" value="${esc(p.base_url)}" placeholder="https://api.deepseek.com/v1" />
          </label>
          <label class="field">
            <span>Temperature</span>
            <input type="number" step="0.05" min="0" max="1" class="pv-temp" value="${p.temperature}" />
          </label>
          <label class="check-inline" style="margin-top:22px;">
            <input type="checkbox" class="pv-vision" ${p.supports_vision ? "checked" : ""} />
            <span>支持图片/截图多模态识别</span>
          </label>
        </div>
      </div>`;
    })
    .join("");

  el.querySelectorAll(".item-card").forEach((card) => {
    const idx = Number(card.dataset.provIdx);
    const p = state.providersData.providers[idx];
    card.querySelector(".pv-enabled").addEventListener("change", (e) => (p.enabled = e.target.checked));
    card.querySelector(".pv-name").addEventListener("input", (e) => (p.name = e.target.value));
    card.querySelector(".pv-proto").addEventListener("change", (e) => {
      p.protocol = e.target.value;
      renderProviders();
    });
    card.querySelector(".pv-model").addEventListener("input", (e) => (p.model = e.target.value));
    card.querySelector(".pv-url").addEventListener("input", (e) => (p.base_url = e.target.value));
    card.querySelector(".pv-temp").addEventListener("input", (e) => (p.temperature = Number(e.target.value)));
    card.querySelector(".pv-vision").addEventListener("change", (e) => (p.supports_vision = e.target.checked));
    card.querySelector(".pv-key")?.addEventListener("input", (e) => (p.new_api_key = e.target.value));

    card.querySelector(".pv-up").addEventListener("click", () => {
      if (idx > 0) {
        [list[idx - 1], list[idx]] = [list[idx], list[idx - 1]];
        renderProviders();
      }
    });
    card.querySelector(".pv-down").addEventListener("click", () => {
      if (idx < list.length - 1) {
        [list[idx + 1], list[idx]] = [list[idx], list[idx + 1]];
        renderProviders();
      }
    });
    card.querySelector(".pv-del")?.addEventListener("click", () => {
      list.splice(idx, 1);
      renderProviders();
    });
    card.querySelector(".pv-test").addEventListener("click", async () => {
      showToast(`正在测试通道 ${p.name}...`, "ok");
      try {
        const res = await api("/api/providers/test", {
          method: "POST",
          body: JSON.stringify({ provider_name: p.name }),
        });
        if (res.ok) showToast(`连通成功：${res.provider} (${res.model})`, "ok");
        else showToast(`连通失败：${res.reason}`, "err");
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  });
}

async function saveProviders() {
  const payload = {
    timeout_seconds: Number(document.getElementById("provTimeout").value) || 30,
    max_retries_per_provider: Number(document.getElementById("provRetries").value) || 2,
    providers: state.providersData.providers.map((p) => ({
      name: p.name,
      protocol: p.protocol,
      enabled: p.enabled,
      model: p.model,
      base_url: p.base_url || "",
      supports_vision: !!p.supports_vision,
      temperature: Number(p.temperature ?? 0.1),
      api_key_env_var: p.api_key_env_var || "",
      new_api_key: p.new_api_key || "",
    })),
  };
  await api("/api/providers", { method: "PUT", body: JSON.stringify(payload) });
  showToast("大模型 API 通道配置已保存");
  await loadProviders();
}

/* ---------------- TAB 6: Human Resolution, Self-Learning Memories & Logs ---------------- */
const MEMORY_TYPE_META = {
  sender_store: { label: "同人门店记忆", cls: "pill-purple" },
  keyword_store: { label: "同店关键词记忆", cls: "pill-blue" },
  intent_case: { label: "相似消息意图记忆", cls: "pill-green" },
  reply_case: { label: "相似问题回复记忆", cls: "pill-amber" },
  ignore_sender: { label: "忽略发送人", cls: "pill-gray" },
  ignore_case: { label: "忽略相似消息", cls: "pill-gray" },
};

async function loadLogs() {
  const status = document.getElementById("logStatusFilter").value;
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  const data = await api(`/api/logs${query}`);
  state.logsData = data;
  const intents = data.available_intents || [];

  const qEl = document.getElementById("humanQueueContainer");
  if (!data.human_queue.length) {
    qEl.innerHTML = `<div class="empty-state">当前没有待人工介入的记录（可在“总览与模拟沙盒”勾选写入日志并发送一条有歧义的消息来测试自动记忆闭环）</div>`;
  } else {
    qEl.innerHTML = data.human_queue
      .map((item) => {
        const ctx = item.context || {};
        const sender = ctx.sender_name || "";
        const text = ctx.text || "";
        const dec = ctx.decision || {};
        const cands = ctx.candidate_stores || [];
        const suggestedKws = (ctx.suggested_keywords || []).join(", ");
        const suggestedTpl = ctx.suggested_template || "";
        const defaultMode = cands.length || (item.reason || "").includes("门店") ? "bind_store" : "bind_intent";

        const candBtnsHtml = cands.length
          ? `<div class="cand-store-bar">
              <span class="small muted">点选正确门店（自动填入下方）：</span>
              ${cands
                .map(
                  (c) => `
                <button type="button" class="cand-store-btn"
                  data-srv="${esc(c.server_id || "")}"
                  data-mch="${esc(c.mch_id || "")}"
                  data-name="${esc(c.name || "")}">
                  ${c.is_online === true ? "🟢 " : c.is_online === false ? "⚪ " : ""}${esc(c.name)} (${esc(c.server_id || "-")}/${esc(c.mch_id)})
                </button>`
                )
                .join("")}
            </div>`
          : "";

        const intentOpts = [
          `<option value="">（不指定 / 保持自动识别）</option>`,
          ...intents.map(
            (it) =>
              `<option value="${esc(it.name)}" ${dec.intent === it.name ? "selected" : ""}>${esc(it.title)} (${esc(it.name)})</option>`
          ),
        ].join("");

        return `
      <div class="item-card mt-8 human-queue-card" data-qid="${item.id}">
        <div class="item-card-head">
          <div class="item-card-head-left">
            <strong>${esc(item.session_name)}</strong>
            ${sender ? `<span class="pill pill-blue">发送人：${esc(sender)}</span>` : ""}
            <span class="pill pill-red">${esc(item.reason)}</span>
            <span class="muted small">${esc((item.created_at || "").slice(0, 19).replace("T", " "))}</span>
          </div>
          <button type="button" class="btn btn-secondary btn-xs resolve-just" data-id="${item.id}">仅标记完成</button>
        </div>
        <div class="small"><strong>客户原文：</strong>${esc(text)}</div>
        ${suggestedTpl ? `<div class="small muted">自动泛化模板预览：<code>${esc(suggestedTpl)}</code></div>` : ""}

        <div class="human-resolve-box">
          ${candBtnsHtml}
          <div class="field-row-3">
            <label class="field">
              <span>人工识别结论（决定自动生成哪种记忆）</span>
              <select class="hq-mode">
                <option value="bind_store" ${defaultMode === "bind_store" ? "selected" : ""}>识别并绑定门店（同人 + 同店关键词记忆）</option>
                <option value="bind_intent" ${defaultMode === "bind_intent" ? "selected" : ""}>识别业务意图（相似消息意图记忆）</option>
                <option value="direct_reply">设为固定回复（相似问题回复记忆）</option>
                <option value="ignore_sender">忽略该发送人（同事/机器人记忆）</option>
                <option value="ignore_case">忽略此类消息（相似模板静默忽略）</option>
              </select>
            </label>
            <label class="field">
              <span>业务动作意图（可选）</span>
              <select class="hq-intent">${intentOpts}</select>
            </label>
            <label class="field">
              <span>记忆生效范围</span>
              <select class="hq-scope">
                <option value="group" selected>仅当前群 / 所属连锁（推荐）</option>
                <option value="global">全局所有群生效</option>
              </select>
            </label>
          </div>

          <div class="field-row-3 hq-store-fields">
            <label class="field">
              <span>服务器 ID (server_id)</span>
              <input type="text" class="hq-srv" placeholder="如 36294" />
            </label>
            <label class="field">
              <span>精确商户 ID (mch_id)</span>
              <input type="text" class="hq-mch" placeholder="如 67264" />
            </label>
            <label class="field">
              <span>正确门店名称</span>
              <input type="text" class="hq-sname" placeholder="如 深圳酷玩电竞（富民店）" />
            </label>
          </div>

          <label class="field hq-reply-field hidden">
            <span>固定标准回复文案（下次遇到相似问题自动直接回复）</span>
            <textarea class="hq-reply" rows="2" placeholder="您好，该功能可在员工小程序「设置-提成规则」中直接开启…"></textarea>
          </label>

          <div class="field-row-2">
            <label class="field">
              <span>同店/相似触发关键词（逗号分隔，留空自动提取）</span>
              <input type="text" class="hq-kws" value="${esc(suggestedKws)}" placeholder="如 酷玩电竞（富民店）, 富民店" />
            </label>
            <label class="field">
              <span>人工备注（便于日后复盘）</span>
              <input type="text" class="hq-note" placeholder="如 确认该员工属于哈雷店，下次免人工" />
            </label>
          </div>

          <div class="item-card-head">
            <div class="item-card-head-left small">
              <label class="check-inline"><input type="checkbox" class="hq-rem-sender" checked /><span>记住此人门店（同人下次自动识别）</span></label>
              <label class="check-inline"><input type="checkbox" class="hq-rem-kw" checked /><span>记住分店关键词（同店同事也生效）</span></label>
              <label class="check-inline"><input type="checkbox" class="hq-rem-case" checked /><span>记住相似消息模式</span></label>
            </div>
            <button type="button" class="btn btn-primary btn-sm resolve-learn" data-id="${item.id}">确认识别并自动生成记忆</button>
          </div>
        </div>
      </div>`;
      })
      .join("");

    qEl.querySelectorAll(".human-queue-card").forEach((card) => {
      const modeSel = card.querySelector(".hq-mode");
      const storeFields = card.querySelector(".hq-store-fields");
      const replyField = card.querySelector(".hq-reply-field");

      const syncModeVisibility = () => {
        const m = modeSel.value;
        storeFields.classList.toggle("hidden", m === "ignore_sender" || m === "ignore_case" || m === "direct_reply");
        replyField.classList.toggle("hidden", m !== "direct_reply");
      };
      syncModeVisibility();
      modeSel.addEventListener("change", syncModeVisibility);

      card.querySelectorAll(".cand-store-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          card.querySelectorAll(".cand-store-btn").forEach((x) => x.classList.remove("selected"));
          btn.classList.add("selected");
          card.querySelector(".hq-srv").value = btn.dataset.srv || "";
          card.querySelector(".hq-mch").value = btn.dataset.mch || "";
          card.querySelector(".hq-sname").value = btn.dataset.name || "";
        });
      });

      card.querySelector(".resolve-just").addEventListener("click", async () => {
        await api(`/api/human-queue/${card.dataset.qid}/resolve`, {
          method: "POST",
          body: JSON.stringify({ resolution_mode: "just_resolve" }),
        });
        showToast("已标记处理完成（未生成记忆）");
        await loadLogs();
        loadOverview();
      });

      card.querySelector(".resolve-learn").addEventListener("click", async () => {
        const mode = modeSel.value;
        const mch = card.querySelector(".hq-mch").value.trim();
        const intent = card.querySelector(".hq-intent").value.trim();
        const reply = card.querySelector(".hq-reply").value.trim();
        if (mode === "bind_store" && !mch) {
          showToast("请先点选上方候选门店或填写精确商户ID (mch_id)", "err");
          return;
        }
        if (mode === "bind_intent" && !intent) {
          showToast("请选择正确的业务动作意图", "err");
          return;
        }
        if (mode === "direct_reply" && !reply) {
          showToast("请填写标准回复文案", "err");
          return;
        }
        const kws = card
          .querySelector(".hq-kws")
          .value.split(/[,，、|]+/)
          .map((x) => x.trim())
          .filter(Boolean);
        const payload = {
          resolution_mode: mode,
          scope: card.querySelector(".hq-scope").value,
          server_id: card.querySelector(".hq-srv").value.trim(),
          mch_id: mch,
          store_name: card.querySelector(".hq-sname").value.trim(),
          intent,
          reply_template: reply,
          custom_keywords: kws,
          remember_sender_store: card.querySelector(".hq-rem-sender").checked,
          remember_keyword_store: card.querySelector(".hq-rem-kw").checked,
          remember_similar_case: card.querySelector(".hq-rem-case").checked,
          note: card.querySelector(".hq-note").value.trim(),
        };
        const res = await api(`/api/human-queue/${card.dataset.qid}/resolve`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        const cnt = res.memory_count || 0;
        const summary = (res.created_memories || [])
          .map((m) => (MEMORY_TYPE_META[m.memory_type]?.label || m.memory_type))
          .join(" + ");
        showToast(cnt ? `已处理并自动生成 ${cnt} 条记忆：${summary}` : "已标记处理完成");
        await loadLogs();
        loadOverview();
      });
    });
  }

  renderMemoriesTable();

  const tbody = document.getElementById("logsTableBody");
  if (!data.messages.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无记录（可在“总览与模拟沙盒”勾选写入日志生成测试记录）</td></tr>`;
  } else {
    tbody.innerHTML = data.messages
      .map(
        (m) => `
      <tr>
        <td class="small muted">${esc((m.created_at || "").slice(0, 19).replace("T", " "))}</td>
        <td><strong>${esc(m.session_name)}</strong><div class="muted small">${esc(m.sender_name)}</div></td>
        <td><span class="pill pill-gray">${esc(m.session_type)} / ${esc(m.carrier_type)}</span></td>
        <td>${esc(m.content_preview)}</td>
        <td><span class="pill ${m.status === "shadow_ready" || m.status === "sent" ? "pill-green" : m.status === "need_human" ? "pill-red" : "pill-gray"}">${esc(m.status)}</span></td>
        <td class="small">${esc(m.intent || "-")}${m.confidence != null ? ` (${Math.round(m.confidence * 100)}%)` : ""}</td>
        <td class="small">${esc(m.reply_text || "-")}</td>
      </tr>`
      )
      .join("");
  }
}

function renderMemoriesTable() {
  const allMems = (state.logsData && state.logsData.memories) || [];
  const typeFilter = document.getElementById("memoryTypeFilter").value;
  const mems = typeFilter ? allMems.filter((m) => m.memory_type === typeFilter) : allMems;

  const enabledCnt = allMems.filter((m) => m.enabled).length;
  const totalHits = allMems.reduce((acc, m) => acc + (Number(m.hit_count) || 0), 0);
  document.getElementById("memorySummaryText").textContent = allMems.length
    ? `共沉淀 ${allMems.length} 条人工记忆（已启用 ${enabledCnt} 条），已累计自动命中复用 ${totalHits} 次`
    : "暂无记忆；在上方处理任意一条转人工记录后，系统会自动生成记忆并显示在此，可随时停用或删除";

  const mBody = document.getElementById("memoryTableBody");
  if (!mems.length) {
    mBody.innerHTML = `<tr><td colspan="5" class="empty-state">暂无匹配的记忆记录</td></tr>`;
    return;
  }
  mBody.innerHTML = mems
    .map((m) => {
      const meta = MEMORY_TYPE_META[m.memory_type] || { label: m.memory_type, cls: "pill-gray" };
      const condParts = [];
      condParts.push(m.scope_group ? `群：${m.scope_group}` : "范围：全局");
      if (m.sender_name) condParts.push(`发送人：${m.sender_name}`);
      if (m.match_keywords && m.match_keywords.length) condParts.push(`关键词：${m.match_keywords.join(" / ")}`);
      if (m.text_template) condParts.push(`模板：${m.text_template}`);

      const resParts = [];
      if (m.mch_id) resParts.push(`门店：${m.store_name || "-"} (服${m.server_id || "-"}/商${m.mch_id})`);
      if (m.resolved_intent) resParts.push(`意图：${m.resolved_intent}`);
      if (m.reply_template) resParts.push(`回复：${m.reply_template}`);
      if (m.resolved_category === "ignore") resParts.push("结论：静默忽略");
      if (m.note) resParts.push(`备注：${m.note}`);

      return `
      <tr class="${m.enabled ? "" : "mem-disabled-row"}">
        <td><span class="pill ${meta.cls}">${esc(meta.label)}</span></td>
        <td class="small">${condParts.map((p) => `<div>${esc(p)}</div>`).join("")}</td>
        <td class="small">${resParts.map((p) => `<div>${esc(p)}</div>`).join("")}</td>
        <td class="small">
          <strong>命中 ${m.hit_count || 0} 次</strong>
          <div class="muted">${m.last_hit_at ? esc(m.last_hit_at.slice(0, 19).replace("T", " ")) : "尚未命中"}</div>
        </td>
        <td>
          <div class="item-card-actions">
            <button type="button" class="btn btn-secondary btn-xs mem-toggle" data-id="${m.id}" data-enabled="${m.enabled ? "1" : "0"}">${m.enabled ? "停用" : "启用"}</button>
            <button type="button" class="btn btn-secondary btn-xs mem-del" data-id="${m.id}">删</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");

  mBody.querySelectorAll(".mem-toggle").forEach((b) => {
    b.addEventListener("click", async () => {
      const next = b.dataset.enabled !== "1";
      await api(`/api/memories/${b.dataset.id}/toggle`, { method: "POST", body: JSON.stringify({ enabled: next }) });
      showToast(next ? "已启用该记忆" : "已停用该记忆");
      await loadLogs();
      loadOverview();
    });
  });
  mBody.querySelectorAll(".mem-del").forEach((b) => {
    b.addEventListener("click", async () => {
      await api(`/api/memories/${b.dataset.id}`, { method: "DELETE" });
      showToast("已删除该记忆");
      await loadLogs();
      loadOverview();
    });
  });
}

async function runMemoryTest() {
  const outEl = document.getElementById("memTestResult");
  outEl.classList.remove("hidden");
  outEl.innerHTML = `<div class="small muted">正在测试记忆召回...</div>`;
  try {
    const res = await api("/api/memories/test", {
      method: "POST",
      body: JSON.stringify({
        session_name: document.getElementById("memTestGroup").value.trim(),
        sender_name: document.getElementById("memTestSender").value.trim(),
        text: document.getElementById("memTestText").value.trim(),
      }),
    });
    const badges = [];
    if (res.ignore_sender_hit) badges.push(`<span class="pill pill-gray">命中忽略发送人：${esc(res.ignore_sender_hit.matched_by)}</span>`);
    if (res.store_text_hit) badges.push(`<span class="pill pill-green">正文命中门店记忆：${esc(res.store_text_hit.store_name)}(${esc(res.store_text_hit.mch_id)})</span>`);
    if (res.store_hit) badges.push(`<span class="pill pill-purple">同人/同店门店记忆：${esc(res.store_hit.matched_by)}</span>`);
    if (res.case_hit) badges.push(`<span class="pill pill-blue">相似案例记忆：${esc(res.case_hit.matched_by)} → ${esc(res.case_hit.resolved_intent || res.case_hit.reply_template || res.case_hit.resolved_category)}</span>`);
    if (!badges.length) badges.push(`<span class="pill pill-gray">未命中确定性记忆（大模型召回参考 ${(res.prompt_hints || []).length} 条）</span>`);
    outEl.innerHTML = `
      <div class="status-pill-row">${badges.join("")}</div>
      <div class="small muted mt-8">泛化模板：<code>${esc(res.normalized_template || "-")}</code></div>
      <pre class="code-box mt-8">${esc(JSON.stringify(res, null, 2))}</pre>
    `;
  } catch (err) {
    outEl.innerHTML = `<div class="small" style="color:#dc2626">${esc(err.message)}</div>`;
  }
}

/* ---------------- Event Bindings ---------------- */
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.getElementById("btnRefresh").addEventListener("click", () => loadTab(state.activeTab));
  document.getElementById("btnSaveTab").addEventListener("click", async () => {
    try {
      if (state.activeTab === "reply") await saveReplyLogic();
      else if (state.activeTab === "flows") await saveActionFlows();
      else if (state.activeTab === "stores") await saveStoreAliases();
      else if (state.activeTab === "whitelist") await saveWhitelistRoi();
      else if (state.activeTab === "providers") await saveProviders();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  document.getElementById("toggleShadowMode").addEventListener("change", async (e) => {
    await api("/api/control/shadow", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
    showToast(e.target.checked ? "已切换为影子模式（安全，不真实发消息）" : "已切换为正式自动发送模式");
    loadOverview();
  });

  document.getElementById("sideLocalToggleBtn").addEventListener("click", async (e) => {
    const act = e.currentTarget.dataset.action || "goto";
    if (act === "stop") {
      await doLocalStop();
    } else if (act === "load") {
      await doLocalLoad(false);
    } else {
      switchTab("providers");
    }
  });

  document.getElementById("btnLocalRefresh").addEventListener("click", loadLocalLlmStatus);
  document.getElementById("btnLocalLoad").addEventListener("click", () => doLocalLoad(false));
  document.getElementById("btnLocalLoadPrimary").addEventListener("click", () => doLocalLoad(true));
  document.getElementById("btnLocalUnload").addEventListener("click", doLocalUnload);
  document.getElementById("btnLocalStop").addEventListener("click", doLocalStop);
  document.getElementById("btnLocalOpenGui").addEventListener("click", async () => {
    const res = await api("/api/local-llm/open-gui", { method: "POST" });
    showToast(res.ok ? res.message : res.reason, res.ok ? "ok" : "err");
  });
  document.getElementById("btnLocalTestVision").addEventListener("click", doLocalTestVision);

  document.getElementById("sidePauseBtn").addEventListener("click", async () => {
    const nextPaused = !(state.overview && state.overview.paused);
    await api("/api/control/pause", { method: "POST", body: JSON.stringify({ enabled: nextPaused }) });
    showToast(nextPaused ? "已触发紧急暂停 (PAUSE)" : "已恢复自动处理", nextPaused ? "err" : "ok");
    loadOverview();
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => applySimPreset(btn.dataset.preset));
  });
  document.getElementById("btnRunSim").addEventListener("click", runSimulation);

  // Reply Logic controls
  document.getElementById("rlMinConf").addEventListener("input", (e) => {
    document.getElementById("rlMinConfVal").textContent = Number(e.target.value).toFixed(2);
  });
  const addIgnore = () => {
    const inp = document.getElementById("inputIgnorePhrase");
    const v = inp.value.trim();
    if (v && !state.replyLogic.group_policy.ignore_short_phrases.includes(v)) {
      state.replyLogic.group_policy.ignore_short_phrases.push(v);
      inp.value = "";
      renderReplyLogic();
    }
  };
  document.getElementById("btnAddIgnorePhrase").addEventListener("click", addIgnore);
  document.getElementById("inputIgnorePhrase").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addIgnore(); }
  });

  const addSensitive = () => {
    const inp = document.getElementById("inputSensitiveKw");
    const v = inp.value.trim();
    if (v && !state.replyLogic.sensitive_keywords.includes(v)) {
      state.replyLogic.sensitive_keywords.push(v);
      inp.value = "";
      renderReplyLogic();
    }
  };
  document.getElementById("btnAddSensitiveKw").addEventListener("click", addSensitive);
  document.getElementById("inputSensitiveKw").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addSensitive(); }
  });

  document.getElementById("btnAddReplyRule").addEventListener("click", () => {
    state.replyLogic.rules.push({
      id: `rule_${Date.now()}`,
      name: "新业务回复规则",
      intent: "",
      enabled: true,
      trigger_hint: "",
      reply_mode: "template",
      template: "您好，已为您处理：{summary}",
      llm_guidance: "",
    });
    renderReplyLogic();
  });

  // Action Flow controls
  document.getElementById("btnNewFlow").addEventListener("click", () => {
    const idx = state.actionFlows.flows.length + 1;
    state.actionFlows.flows.push({
      name: `custom_flow_${idx}`,
      title: `新建操作流 ${idx}`,
      description: "描述客户发什么消息时触发此操作流",
      enabled: true,
      risk_level: "read",
      requires_browser: true,
      required_fields: [{ name: "order_no", label: "订单号" }],
      optional_fields: [],
      summary_template: "已查询 {{order_no}}：{{result_text}}",
      steps: [
        { type: "goto", label: "打开目标页面", url: "https://example.com/?q={{order_no}}", selector: "", value: "", key: "Enter", timeout_ms: 10000, ms: 1000, save_as: "", is_final_submit: false },
        { type: "extract_text", label: "抓取结果文本", url: "", selector: "h1", value: "", key: "Enter", timeout_ms: 10000, ms: 1000, save_as: "result_text", is_final_submit: false },
      ],
    });
    state.selectedFlowIdx = state.actionFlows.flows.length - 1;
    renderActionFlows();
  });

  // Store Catalog & Aliases controls
  document.getElementById("catMinScore").addEventListener("input", (e) => {
    document.getElementById("catMinScoreVal").textContent = Number(e.target.value).toFixed(2);
  });
  document.getElementById("catMargin").addEventListener("input", (e) => {
    document.getElementById("catMarginVal").textContent = Number(e.target.value).toFixed(2);
  });
  document.getElementById("btnNewChain").addEventListener("click", () => {
    const idx = (state.storeCatalog.chains || []).length + 1;
    state.storeCatalog.chains.push({
      id: `chain_${idx}`,
      name: `新连锁清单 ${idx}`,
      brand: "",
      city: "",
      group_patterns: [],
      stores: [],
    });
    state.selectedChainIdx = state.storeCatalog.chains.length - 1;
    renderStoreCatalog();
  });
  document.querySelectorAll("[data-cat-preset]").forEach((btn) => {
    btn.addEventListener("click", () => applyCatPreset(btn.dataset.catPreset));
  });
  document.getElementById("btnRunCatTest").addEventListener("click", runCatTest);
  const addIgnoreSender = () => {
    const inp = document.getElementById("inputIgnoreSender");
    const v = inp.value.trim();
    if (v && !state.storeAliases.ignore_sender_patterns.includes(v)) {
      state.storeAliases.ignore_sender_patterns.push(v);
      inp.value = "";
      renderStoreAliases();
    }
  };
  document.getElementById("btnAddIgnoreSender").addEventListener("click", addIgnoreSender);
  document.getElementById("inputIgnoreSender").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addIgnoreSender(); }
  });
  document.getElementById("btnAddStoreAlias").addEventListener("click", () => {
    state.storeAliases.aliases.push({
      name: "新门店别名",
      enabled: true,
      match_group: "",
      match_keywords: [],
      server_id: "",
      mch_id: "",
      store_name: "",
      note: "",
    });
    renderStoreAliases();
  });

  // ROI live SVG redraw
  document.getElementById("roiInputs").addEventListener("input", drawRoiSvg);

  // Add custom provider + domestic preset chips
  document.querySelectorAll("[data-prov-preset]").forEach((btn) => {
    btn.addEventListener("click", () => addDomesticProviderPreset(btn.dataset.provPreset));
  });
  document.getElementById("btnAddProvider").addEventListener("click", () => {
    const n = state.providersData.providers.length + 1;
    state.providersData.providers.splice(Math.max(0, state.providersData.providers.length - 1), 0, {
      name: `custom-api-${n}`,
      protocol: "openai_compatible",
      enabled: true,
      model: "gpt-4o-mini",
      base_url: "https://api.example.com/v1",
      supports_vision: false,
      temperature: 0.1,
      api_key_env_var: `CUSTOM_API_${n}_KEY`,
      has_api_key: false,
      new_api_key: "",
      ready: false,
      status: "missing_api_key",
    });
    renderProviders();
  });

  document.getElementById("logStatusFilter").addEventListener("change", loadLogs);
  document.getElementById("memoryTypeFilter").addEventListener("change", renderMemoriesTable);
  document.getElementById("btnTestMemory").addEventListener("click", runMemoryTest);

  // Listener & ROI & Yinxing login controls
  document.getElementById("sideListenerToggleBtn")?.addEventListener("click", (e) => {
    const act = e.currentTarget.dataset.action;
    if (act === "stop") stopListener();
    else startListener("shadow");
  });
  document.getElementById("btnStartShadowListener")?.addEventListener("click", () => startListener("shadow"));
  document.getElementById("btnStartLiveListener")?.addEventListener("click", () => startListener("run"));
  document.getElementById("btnStopListener")?.addEventListener("click", stopListener);
  document.getElementById("btnRefreshListener")?.addEventListener("click", loadOverview);
  document.getElementById("btnCaptureRoiPreview")?.addEventListener("click", captureRoiLivePreview);
  document.getElementById("btnOpenYinxingLogin")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/web-actions/open-login", { method: "POST" });
      showToast(res.message || "已弹出银杏登录浏览器", "ok");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // Initial load
  loadOverview();
});
