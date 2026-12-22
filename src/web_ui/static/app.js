/* WeCom Autopilot Visual Control Panel Frontend */

const TAB_META = {
  overview: {
    title: "总览与模拟沙盒",
    subtitle: "查看系统状态，随时模拟外部群/单聊消息测试当前回复逻辑与操作流",
    saveable: false,
  },
  shadow: {
    title: "影子实况与操作流可视化",
    subtitle: "实时追踪每一条外部群消息的「收件 → 门店定位 → 银杏拟操作步骤 → 拟回复」全链路推演过程",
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
  { value: "select_yinxing_deduct_coupons", label: "银杏选择清除抵扣券：点「选择清除」按关键词勾选弹窗抵扣券 (select_yinxing_deduct_coupons)" },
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
  shadowFeed: null,
  shadowFilter: "shadow_ready",
  shadowSubfilter: "all",
  shadowAutoTimer: null,
  selectedShadowHashes: new Set(),
  expandedStepHashes: new Set(),
  expandedJsonHashes: new Set(),
  expandedResolveHashes: new Set(),
  lastShadowSignature: "",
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
    else if (tab === "shadow") await loadShadowFeed();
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

  const shadowCnt = (data.stats && data.stats.by_status && data.stats.by_status.shadow_ready) || 0;
  const badge = document.getElementById("navShadowBadge");
  if (badge) badge.textContent = String(shadowCnt);

  renderSidebarLocalStatus(data.local_llm);
  loadOverviewShadowPreview();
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
    const trace = res.trace;
    if (trace) {
      box.innerHTML = renderVisualTraceCard(trace, {
        compact: true,
        isSandbox: true,
        defaultExpandSteps: false,
        simulatorEngine: res.simulator_engine,
      });
      bindTraceCardEvents(box);
    } else {
      box.innerHTML = `<pre class="code-box">${esc(JSON.stringify(out, null, 2))}</pre>`;
    }
    if (document.getElementById("simSaveDb").checked) loadOverview();
  } catch (err) {
    box.innerHTML = `<div class="empty-state" style="color:#dc2626">${esc(err.message)}</div>`;
  }
}

/* ---------------- Visual Shadow Flow & Trace Renderer ---------------- */
const INTENT_SHORT_META = {
  yinxing_cancel_coupon: { icon: "🎟️", label: "核销/作废优惠券", priority: 10 },
  yinxing_clear_treat: { icon: "🤝", label: "删除请客关联", priority: 11 },
  yinxing_clear_deduct_coupons: { icon: "🗑️", label: "清零抵扣券", priority: 12 },
  yinxing_select_clear_deduct_coupons: { icon: "☑️", label: "选择清除抵扣券", priority: 12 },
  yinxing_unbind_member: { icon: "🔓", label: "会员解绑", priority: 14 },
  yinxing_clear_netfee: { icon: "🧹", label: "清空网费(本金+赠送)", priority: 15 },
  yinxing_points_adjust: { icon: "⭐", label: "补扣/修改积分", priority: 20 },
  yinxing_netfee_adjust: { icon: "💰", label: "补扣网费", priority: 30 },
  yinxing_issue_coupon: { icon: "🎁", label: "发放优惠券", priority: 40 },
  yinxing_update_level: { icon: "👑", label: "修改会员等级", priority: 50 },
  yinxing_member_info: { icon: "🔍", label: "会员信息查询", priority: 60 },
};

function parseIntentList(raw) {
  if (Array.isArray(raw)) {
    return Array.from(new Set(raw.map((x) => String(x || "").trim()).filter(Boolean)));
  }
  return Array.from(
    new Set(
      String(raw || "")
        .split(/[+,，、\s]+/)
        .map((x) => x.trim())
        .filter(Boolean)
    )
  );
}

function sortIntentList(list) {
  return parseIntentList(list).sort((a, b) => {
    const pa = INTENT_SHORT_META[a]?.priority ?? 99;
    const pb = INTENT_SHORT_META[b]?.priority ?? 99;
    return pa - pb;
  });
}

function formatIntentDisplay(raw) {
  const arr = sortIntentList(raw);
  if (!arr.length) return "-";
  return arr
    .map((name) => {
      const m = INTENT_SHORT_META[name];
      return m ? `${m.icon} ${m.label}` : name;
    })
    .join(" ➔ ");
}

function renderIntentMultiPicker(intents, initialRaw) {
  const initialSet = new Set(sortIntentList(initialRaw));
  const chipsHtml = (intents || [])
    .map((it) => {
      const m = INTENT_SHORT_META[it.name] || { icon: "⚡", label: it.title || it.name };
      const isSel = initialSet.has(it.name);
      return `
        <button type="button" class="intent-chip-btn${isSel ? " selected" : ""}" data-intent="${esc(it.name)}" title="${esc(it.title || it.name)} (${esc(it.name)})">
          <span class="intent-chip-order${isSel ? "" : " hidden"}"></span>
          <span>${esc(m.icon)} ${esc(m.label)}</span>
        </button>`;
    })
    .join("");

  return `
    <div class="intent-picker-box" data-selected-intents="${esc(sortIntentList(Array.from(initialSet)).join("+"))}">
      <div class="intent-picker-head">
        <span class="small" style="font-weight:700;color:#334155;">业务动作意图（可多选，支持 2～3 步复合工作流；不选则保持自动识别）：</span>
        <button type="button" class="btn btn-secondary btn-xs intent-clear-btn">清空重选</button>
      </div>
      <div class="intent-chip-grid">${chipsHtml}</div>
      <div class="intent-order-preview empty"></div>
    </div>
  `;
}

function bindIntentMultiPicker(rootEl) {
  const box = rootEl && rootEl.querySelector(".intent-picker-box");
  if (!box) return { getIntents: () => [], getIntentStr: () => "" };

  let selected = sortIntentList(box.dataset.selectedIntents || "");

  const syncUi = () => {
    selected = sortIntentList(selected);
    box.dataset.selectedIntents = selected.join("+");
    box.querySelectorAll(".intent-chip-btn").forEach((btn) => {
      const name = btn.dataset.intent;
      const idx = selected.indexOf(name);
      const isSel = idx !== -1;
      btn.classList.toggle("selected", isSel);
      const ord = btn.querySelector(".intent-chip-order");
      if (ord) {
        ord.textContent = isSel ? String(idx + 1) : "";
        ord.classList.toggle("hidden", !isSel);
      }
    });
    const prev = box.querySelector(".intent-order-preview");
    if (prev) {
      if (!selected.length) {
        prev.classList.add("empty");
        prev.innerHTML = `<span>未指定具体动作（仅绑定门店或保持 AI 自动识别）</span>`;
      } else {
        prev.classList.remove("empty");
        const prefix =
          selected.length >= 2
            ? `<strong>已选 ${selected.length} 步复合流（核销/扣减自动前置）：</strong>`
            : `<strong>已选单步动作：</strong>`;
        const flowText = selected
          .map((name, i) => {
            const m = INTENT_SHORT_META[name];
            const txt = m ? `${m.icon} ${m.label}` : name;
            return `<span class="pill pill-purple" style="font-size:11px;padding:2px 7px;">${i + 1}. ${esc(txt)}</span>`;
          })
          .join(" ➔ ");
        prev.innerHTML = `${prefix}${flowText}`;
      }
    }
  };

  box.querySelectorAll(".intent-chip-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const name = btn.dataset.intent;
      if (selected.includes(name)) selected = selected.filter((x) => x !== name);
      else selected.push(name);
      syncUi();
    });
  });
  box.querySelector(".intent-clear-btn")?.addEventListener("click", () => {
    selected = [];
    syncUi();
  });
  syncUi();

  return {
    getIntents: () => [...selected],
    getIntentStr: () => selected.join("+"),
  };
}

function formatLocalTime(isoStr) {
  if (!isoStr) return "刚刚";
  try {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr).slice(0, 19).replace("T", " ");
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  } catch {
    return String(isoStr).slice(0, 19).replace("T", " ");
  }
}

function highlightMsgText(raw) {
  let s = esc(raw || "");
  s = s.replace(/(?<!\d)(\d{8})(?!\d)/g, '<span class="hl-uid">$1</span>');
  s = s.replace(/(补发?|扣掉?|扣除?|核销|退回|发|加)\s*([+-]?\d+(?:\.\d+)?)\s*(元|块|网费|积分|小时|张)/g, '$1<span class="hl-money">$2$3</span>');
  return s;
}

function renderBrowserStepRow(step) {
  const submitCls = step.is_final_submit ? " is-submit" : "";
  const tagsHtml = (step.meta_tags || [])
    .map((t) => `<span class="bp-mini-tag">${esc(t)}</span>`)
    .join("");
  return `
    <div class="bp-step-row${submitCls}">
      <div class="bp-step-top">
        <span class="bp-step-num">#${esc(step.index)}</span>
        <span class="bp-step-kind">${step.is_final_submit ? "🛡️ " : ""}${esc(step.kind_label)}</span>
        <span class="bp-step-detail">${esc(step.detail || step.label)}</span>
      </div>
      ${tagsHtml ? `<div class="bp-step-tags">${tagsHtml}</div>` : ""}
    </div>
  `;
}

function renderVisualTraceCard(t, opts = {}) {
  const compact = !!opts.compact;
  const isSandbox = !!opts.isSandbox;
  const defaultExpand = !!opts.defaultExpandSteps;

  const effectiveKind = t.status === "received" ? "processing" : t.outcome_kind;
  const kindBadgeMap = {
    shadow_executed: ["影子推演完成", "pill-green"],
    sent: ["正式已执行", "pill-green"],
    awaiting_confirm: ["⏸ 实机已填表 · 待你确认提交", "pill-blue"],
    missing_fields: ["信息缺失 · 追问客户", "pill-amber"],
    direct_reply: ["直接拟回复", "pill-blue"],
    processing: ["AI 推理处理中...", "pill-blue"],
    need_human: [t.gate?.label || "已拦截转人工", "pill-red"],
    ignored: [t.gate?.label || "0ms 静默忽略", "pill-gray"],
    failed: ["执行异常", "pill-red"],
  };
  const [statusLabel, statusCls] = kindBadgeMap[effectiveKind] || [t.status || "已处理", "pill-gray"];

  const confStr = t.confidence != null ? `${Math.round(Number(t.confidence) * 100)}%` : "";
  const providerLabel = t.provider_used || opts.simulatorEngine || "-";

  // Stage 1: WeCom incoming message
  const stage1Html = `
    <div class="stage-node tone-blue">
      <div class="stage-title">
        <span><span class="stage-step-dot">1</span>企微收件</span>
        <span class="pill pill-gray" style="font-size:10.5px;padding:1px 6px;">${esc(t.carrier_type || "text")}</span>
      </div>
      <div class="msg-quote-box">${highlightMsgText(t.content_preview || "(空内容)")}</div>
      <div class="small muted">发件人：<strong>${esc(t.sender_name || "未知")}</strong></div>
    </div>
  `;

  // Stage 2: Store resolution
  const st = t.store || {};
  let stage2Tone = "";
  let stage2Body = "";
  if (st.status === "matched") {
    stage2Tone = "tone-ok";
    stage2Body = `
      <div class="store-main-name">${esc(st.store_name || "-")}</div>
      <div class="store-id-row">
        ${st.server_id ? `<span class="kv-chip">服 ${esc(st.server_id)}</span>` : ""}
        ${st.mch_id ? `<span class="kv-chip uid">商 ${esc(st.mch_id)}</span>` : ""}
        ${st.is_online === true ? `<span class="kv-chip credit">在线</span>` : ""}
      </div>
      <div class="small muted">
        ${st.chain_name ? `${esc(st.chain_name)} · ` : ""}来源：<strong>${esc(st.source_label || st.source || "-")}</strong>${st.query ? `「${esc(st.query)}」` : ""}${st.score != null ? ` · 匹配 ${Math.round(Number(st.score) * 100)}%` : ""}
      </div>
    `;
  } else if (st.status === "ambiguous" || st.status === "not_found") {
    stage2Tone = "tone-warn";
    stage2Body = `
      <div class="small" style="color:#92400e;font-weight:700;">${st.status === "ambiguous" ? "⚠ 多门店歧义 / 缺少分店线索" : "⚠ 当前连锁内未匹配门店"}</div>
      <div class="small muted">${esc(st.reason || "已按严格连锁边界拦截，待人工核实")}</div>
      ${st.chain_name ? `<div class="small muted">所属连锁：${esc(st.chain_name)}</div>` : ""}
    `;
  } else if (st.status === "unverified" || st.status === "keyword_only") {
    stage2Tone = "";
    stage2Body = `
      <div class="small"><strong>提取关键词：</strong>${esc(st.store_name || "-")}</div>
      <div class="small muted">${esc(st.reason || "将按门店关键词搜索")}</div>
    `;
  } else {
    stage2Tone = "";
    stage2Body = `<div class="small muted">${t.outcome_kind === "ignored" ? "前置过滤忽略，无需查店" : t.gate?.code === "llm_offline" ? "本地模型离线未进入解析" : "本次无需门店定位"}</div>`;
  }
  const stage2Html = `
    <div class="stage-node ${stage2Tone}">
      <div class="stage-title">
        <span><span class="stage-step-dot">2</span>门店定位</span>
        ${st.status === "matched" ? '<span class="pill pill-green" style="font-size:10.5px;padding:1px 6px;">精准命中</span>' : ""}
      </div>
      ${stage2Body}
    </div>
  `;

  // Stage 3: Yinxing workflow planned / simulated operations
  const steps = t.workflow_steps || [];
  let stage3Tone = "tone-blue";
  let stage3Body = "";
  const arData = t.raw_audit?.action_result?.data || {};
  const arEngine = String(arData._engine || "");
  const apiPreview = arData._api_preview || null;
  const engineTagHtml =
    arEngine === "api_direct"
      ? `<span class="pill pill-blue" style="font-size:10px;padding:1px 6px;">⚡ API直连${arData._elapsed_ms ? ` ${arData._elapsed_ms}ms` : ""}</span>`
      : arEngine === "browser_fallback"
        ? `<span class="pill pill-amber" style="font-size:10px;padding:1px 6px;" title="${esc(arData._fallback_reason || "")}">🌐 浏览器兜底</span>`
        : arEngine === "browser"
          ? `<span class="pill pill-gray" style="font-size:10px;padding:1px 6px;">🌐 浏览器</span>`
          : "";
  if (t.outcome_kind === "awaiting_confirm") {
    stage3Tone = "tone-blue";
    const shotHtml = t.screenshot_url
      ? `
        <div class="confirm-shot-box">
          <div class="confirm-shot-cap">
            <span>📸 银杏实机填表刹车截图（未点提交）</span>
            <a href="${esc(t.screenshot_url)}" target="_blank" style="color:#0369a1;text-decoration:underline;">看高清大图 ↗</a>
          </div>
          <a href="${esc(t.screenshot_url)}" target="_blank"><img src="${esc(t.screenshot_url)}" alt="银杏提交前实景截图" /></a>
        </div>`
      : apiPreview
        ? `
          <div class="confirm-shot-box" style="padding:8px 10px;">
            <div class="small" style="color:#0369a1;font-weight:700;">⚡ API 直连已预查就绪（尚未发出写请求）</div>
            <div class="small muted mt-4">接口：<code>${esc(apiPreview.endpoint || "-")}</code></div>
            <div class="small" style="color:#0f172a;margin-top:4px;">${esc(t.raw_audit?.action_result?.summary || "")}</div>
          </div>`
        : "";
    const brakeLead =
      arEngine === "api_direct"
        ? "⏸ 已通过银杏 API 预查完毕并锁定目标参数，停在最终写接口前等你核对："
        : "⏸ 已在银杏网页版实机选店并填好表单，停在提交前一步等你核对：";
    stage3Body = `
      <div class="small" style="color:#0369a1;font-weight:700;">${brakeLead}</div>
      <div class="wf-steps-stack">
        ${steps
          .map(
            (s) => `
          <div class="wf-step-mini tone-${esc(s.tone || "other")}">
            <div class="wf-step-mini-head">
              <span class="wf-step-mini-title">${esc(s.icon || "⚡")} ${esc(s.title)}</span>
              <span class="pill pill-blue" style="font-size:10px;padding:1px 6px;">待确认提交</span>
            </div>
            <div class="wf-step-mini-page">银杏页面：${esc(s.target_page || "-")}</div>
            ${s.params?.length ? `<div class="wf-step-params">${s.params.map((p) => `<span class="kv-chip ${esc(p.tone || "")}">${esc(p.label)}: ${esc(p.value)}</span>`).join("")}</div>` : ""}
          </div>`
          )
          .join("")}
      </div>
      ${shotHtml}
    `;
  } else if (t.outcome_kind === "need_human" || t.outcome_kind === "failed") {
    stage3Tone = "tone-danger";
    const plannedNote = steps.length
      ? `<div class="wf-steps-stack mt-8">${steps
          .map(
            (s) => `
          <div class="wf-step-mini tone-${esc(s.tone || "other")}">
            <div class="wf-step-mini-head">
              <span class="wf-step-mini-title">${esc(s.icon || "⚡")} ${esc(s.title)}</span>
              <span class="pill pill-red" style="font-size:10px;padding:1px 6px;">已拦截未执行</span>
            </div>
            ${s.params?.length ? `<div class="wf-step-params">${s.params.map((p) => `<span class="kv-chip ${esc(p.tone || "")}">${esc(p.label)}: ${esc(p.value)}</span>`).join("")}</div>` : ""}
          </div>`
          )
          .join("")}</div>`
      : "";
    stage3Body = `
      <div class="gate-alert-box">
        <strong>🛡️ ${esc(t.gate?.label || "安全守卫拦截")}</strong>
        <div class="mt-8">${esc(t.reason || "触发人工接管条件")}</div>
      </div>
      ${plannedNote}
    `;
  } else if (t.outcome_kind === "missing_fields") {
    stage3Tone = "tone-warn";
    stage3Body = `
      <div class="small" style="color:#92400e;font-weight:700;">⏸ 暂不操作银杏后台（缺少必填信息）</div>
      <div class="wf-step-params">
        ${(t.missing_fields || []).map((mf) => `<span class="kv-chip deduct">缺失：${esc(mf)}</span>`).join("")}
      </div>
      ${
        steps.length
          ? `<div class="small muted">识别意图：<strong>${esc(steps.map((s) => s.title).join(" → "))}</strong>，待客户补充后自动执行</div>`
          : ""
      }
    `;
  } else if (t.outcome_kind === "ignored") {
    stage3Tone = "";
    stage3Body = `
      <div class="small muted">预筛直接静默跳过，0ms 拦截，不消耗模型与银杏操作。</div>
      <div class="small muted">原因：${esc(t.reason || "-")}</div>
    `;
  } else if (steps.length) {
    stage3Tone = t.is_composite ? "tone-purple" : "tone-ok";
    stage3Body = `
      <div class="wf-steps-stack">
        ${steps
          .map((s, idx) => {
            const conn =
              idx < steps.length - 1
                ? `<div class="wf-step-connector">↓ 顺序执行（前置失败自动熔断）</div>`
                : "";
            const stepTag =
              steps.length > 1
                ? `<span class="pill pill-purple" style="font-size:10px;padding:1px 6px;">步骤 ${s.step_no}/${s.total_steps} · ${esc(s.phase)}</span>`
                : `<span class="pill pill-green" style="font-size:10px;padding:1px 6px;">${s.shadow_simulated ? "影子推演" : "拟执行"}</span>`;
            return `
              <div class="wf-step-mini tone-${esc(s.tone || "other")}">
                <div class="wf-step-mini-head">
                  <span class="wf-step-mini-title">${esc(s.icon || "⚡")} ${esc(s.title)}</span>
                  ${stepTag}
                </div>
                <div class="wf-step-mini-page">银杏页面：${esc(s.target_page || "-")}</div>
                ${
                  s.params && s.params.length
                    ? `<div class="wf-step-params">${s.params
                        .map((p) => `<span class="kv-chip ${esc(p.tone || "")}">${esc(p.label)}: ${esc(p.value)}</span>`)
                        .join("")}</div>`
                    : ""
                }
              </div>
              ${conn}
            `;
          })
          .join("")}
      </div>
    `;
  } else {
    stage3Tone = "tone-blue";
    stage3Body = `<div class="small muted">纯文本咨询 / 记忆直回，无需调用银杏网页动作。</div>`;
  }

  const stage3Html = `
    <div class="stage-node ${stage3Tone}">
      <div class="stage-title">
        <span><span class="stage-step-dot">3</span>银杏拟操作${t.is_composite ? `（${steps.length}步复合流）` : ""}</span>
        ${engineTagHtml}
      </div>
      ${stage3Body}
    </div>
  `;

  // Stage 4: Draft reply or escalation exit + inline quick-resolve buttons
  const hq = t.human_queue || null;
  const canInlineResolve = !isSandbox && hq && hq.queue_id != null;
  const traceKey = String(t.msg_hash || t.rowid || "");
  const isResolveOpen = !!(canInlineResolve && !hq.resolved && traceKey && state.expandedResolveHashes.has(traceKey));

  const formatResolutionSummary = (resObj) => {
    if (!resObj || typeof resObj !== "object") return "已标记处理完成";
    const m = resObj.resolution_mode || "";
    const memCnt = Array.isArray(resObj.created_memory_ids) ? resObj.created_memory_ids.length : 0;
    const memTag = memCnt ? ` · 已自动生成 ${memCnt} 条记忆` : "";
    if (m === "colleague_handled") return `🤝 同事已处理自动归档（${resObj.company_name || "重庆玩吧"}·${resObj.colleague_name || "同事"} 回复「${resObj.colleague_reply || "好了"}」）`;
    if (m === "reprocess_execute") return `🔄 人工修正后已重新识别并在银杏执行：${resObj.executed_summary || "成功"}${resObj.suggested_reply ? ` · 话术「${resObj.suggested_reply}」` : ""}${memTag}`;
    if (m === "confirmed_execute") return `已人工确认并在银杏真实执行：${resObj.executed_summary || "成功"}${resObj.suggested_reply ? ` · 话术「${resObj.suggested_reply}」` : ""}`;
    if (m === "bind_store") return `绑定门店：${resObj.store_name || resObj.mch_id || "-"}${resObj.mch_id ? ` (${resObj.mch_id})` : ""}${resObj.intent ? ` · 意图：${formatIntentDisplay(resObj.intent)}` : ""}${memTag}`;
    if (m === "bind_intent") return `改判意图：${formatIntentDisplay(resObj.intents?.length ? resObj.intents : resObj.intent)}${memTag}`;
    if (m === "direct_reply") return `设为固定回复${memTag}`;
    if (m === "ignore_sender") return `忽略发件人${memTag}`;
    if (m === "ignore_case") return `忽略此类消息${memTag}`;
    return `已标记完成${memTag}`;
  };

  let stage4Tone = "";
  let stage4Body = "";
  if (t.reply_text) {
    const isAsk = t.outcome_kind === "missing_fields";
    stage4Tone = isAsk ? "tone-warn" : "tone-ok";
    const quoteEnabled = state.shadowFeed ? state.shadowFeed.quote_original_message !== false : true;
    const rawPreview = String(t.content_preview || "").replace(/\s+/g, " ").trim();
    const quoteSnippet = rawPreview.length > 44 ? `${rawPreview.slice(0, 44)}…` : rawPreview;
    const quoteBoxHtml =
      (quoteEnabled || t.sender?.quoted) && quoteSnippet
        ? `<div class="wecom-quote-chip" title="正式发企微时将右键原消息点击「引用」后回复">↳ 引用 ${esc(t.sender_name || "客户")}：「${esc(quoteSnippet)}」</div>`
        : "";
    const sentMeta = t.sender?.sent
      ? t.sender?.quoted
        ? "✅ 已引用原消息并发送到企微"
        : "✅ 已发送到企微"
      : quoteEnabled
        ? "🔒 影子推演 · 正式发送时将引用原消息"
        : "🔒 影子推演 · 未发往企微";
    stage4Body = `
      ${quoteBoxHtml}
      <div class="wecom-reply-card${isAsk ? " ask-bubble" : ""}">${esc(t.reply_text)}</div>
      <div class="small muted">${sentMeta}</div>
    `;
  } else if (t.outcome_kind === "awaiting_confirm") {
    if (hq && hq.resolved) {
      stage4Tone = "tone-ok";
      stage4Body = `
        <div class="resolved-pill-box">
          <strong>✅ 已确认闭环</strong>
          <div>${esc(formatResolutionSummary(hq.resolution))}</div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:4px;">
            ${hq.resolution?.suggested_reply ? `<button type="button" class="btn btn-chip btn-xs trace-copy-reply" data-reply="${esc(hq.resolution.suggested_reply)}">📋 复制话术「${esc(hq.resolution.suggested_reply)}」</button>` : ""}
            ${hq.resolution?.result_screenshot ? `<a href="${esc(hq.resolution.result_screenshot)}" target="_blank" style="color:#047857;font-weight:700;">查看提交后实景截图 ↗</a>` : ""}
          </div>
        </div>
      `;
    } else if (canInlineResolve) {
      stage4Tone = "tone-blue";
      const confirmLabel = `${st.store_name || "目标门店"} · ${steps.map((s) => `${s.title}(${(s.params || []).map((p) => p.value).join("/")})`).join(" → ")}`;
      stage4Body = `
        <div class="small" style="color:#0369a1;font-weight:700;">✋ 请核对左侧实机截图与参数</div>
        <div class="small muted">确认门店、会员ID、金额/券均正确后，点击下方按钮真正提交到银杏后台（仍不向企微群发消息）：</div>
        <div class="quick-act-grid">
          <button type="button" class="btn-confirm-exec btn-quick-full trace-confirm-exec" data-qid="${esc(hq.queue_id)}" data-summary="${esc(confirmLabel)}">🚀 确认无误 · 立即真提交到银杏</button>
          <button type="button" class="btn-quick-soft tone-ok trace-quick-op" data-qid="${esc(hq.queue_id)}" data-op="just_resolve">✕ 不提交 · 归档</button>
          <button type="button" class="btn-quick-soft trace-toggle-btn" data-target="resolve">⚡ 纠偏门店/意图</button>
        </div>
      `;
    } else {
      stage4Tone = "tone-blue";
      stage4Body = `<div class="small muted">已停在提交前一步，等待确认。</div>`;
    }
  } else if (t.outcome_kind === "need_human") {
    if (hq && hq.resolved) {
      stage4Tone = "tone-ok";
      stage4Body = `
        <div class="resolved-pill-box">
          <strong>✅ 人工已快捷处理</strong>
          <div>${esc(formatResolutionSummary(hq.resolution))}</div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:4px;">
            ${hq.resolution?.suggested_reply ? `<button type="button" class="btn btn-chip btn-xs trace-copy-reply" data-reply="${esc(hq.resolution.suggested_reply)}">📋 复制话术「${esc(hq.resolution.suggested_reply)}」</button>` : ""}
            ${hq.resolution?.result_screenshot ? `<a href="${esc(hq.resolution.result_screenshot)}" target="_blank" style="color:#047857;font-weight:700;">查看执行后截图 ↗</a>` : ""}
          </div>
          ${hq.resolved_at ? `<div class="muted" style="font-size:11px;">处理于 ${esc(formatLocalTime(hq.resolved_at))}</div>` : ""}
        </div>
      `;
    } else if (canInlineResolve) {
      stage4Tone = "tone-danger";
      stage4Body = `
        <div class="small" style="color:#991b1b;font-weight:700;">🚨 待人工确认（队列 #${esc(hq.queue_id)}）</div>
        <div class="small muted">可直接在此快捷处理并生成长期记忆，无需切页：</div>
        <div class="quick-act-grid">
          <button type="button" class="btn btn-primary btn-xs btn-quick-full trace-toggle-btn" data-target="resolve">${isResolveOpen ? "收起快捷处理面板" : "⚡ 快捷处理 / 选店建记忆"}</button>
          <button type="button" class="btn-quick-soft tone-ok trace-quick-op" data-qid="${esc(hq.queue_id)}" data-op="just_resolve">✓ 标记完成</button>
          <button type="button" class="btn-quick-soft tone-warn trace-quick-op" data-qid="${esc(hq.queue_id)}" data-op="ignore_case">✕ 忽略此类</button>
          <button type="button" class="btn-quick-soft btn-quick-full trace-quick-op" data-qid="${esc(hq.queue_id)}" data-op="ignore_sender">🔇 忽略该发件人（同事/机器人）</button>
        </div>
      `;
    } else {
      stage4Tone = "tone-danger";
      stage4Body = `
        <div class="small" style="color:#991b1b;font-weight:700;">🚨 已静默推入待人工队列</div>
        <div class="small muted">未向客户群发言，等待人工确认并沉淀记忆。</div>
        ${!isSandbox ? `<button type="button" class="btn btn-secondary btn-xs mt-8 trace-goto-human">前往人工队列处理 →</button>` : ""}
      `;
    }
  } else if (effectiveKind === "processing") {
    stage4Tone = "tone-blue";
    stage4Body = `<div class="small" style="color:#1e40af;font-weight:600;">⏳ 本地大模型正在推理分析中，稍后自动刷新结果...</div>`;
  } else {
    stage4Tone = "";
    stage4Body = `<div class="small muted">静默结束，未向企微群发送任何消息。</div>`;
  }
  const stage4Html = `
    <div class="stage-node ${stage4Tone}">
      <div class="stage-title">
        <span><span class="stage-step-dot">4</span>${t.reply_text ? "拟回复预览" : hq?.resolved ? "已人工闭环" : "快捷处理 / 出口"}</span>
      </div>
      ${stage4Body}
    </div>
  `;

  // Inline quick-resolve & self-learning memory drawer (for unresolved need_human cards)
  let resolveDrawerHtml = "";
  if (canInlineResolve && !hq.resolved) {
    const cands = hq.candidate_stores || [];
    const suggestedKws = (hq.suggested_keywords || []).join(", ");
    const suggestedTpl = hq.suggested_template || "";
    const intents = (state.shadowFeed && state.shadowFeed.available_intents) || [];
    const isStoreIssue = t.gate?.code === "store_ambiguous" || (t.reason || "").includes("门店") || (t.reason || "").includes("歧义") || (cands.length > 0 && t.store?.status !== "matched");
    const defaultMode = isStoreIssue ? "bind_store" : "bind_intent";
    const intentPickerHtml = renderIntentMultiPicker(intents, t.intent || "");
    const candsHtml = cands.length
      ? `
        <div>
          <div class="cand-store-filter-row">
            <span class="small" style="font-weight:700;color:#334155;">点选正确门店（共 ${cands.length} 家候选，点完自动填入下方）：</span>
            ${cands.length > 6 ? `<input type="text" class="cand-store-filter-input iqr-cand-filter" placeholder="输入关键词过滤候选店..." />` : ""}
          </div>
          <div class="cand-store-scroll">
            ${cands
              .map(
                (c) => `
              <button type="button" class="cand-store-btn iqr-cand-btn"
                data-srv="${esc(c.server_id || "")}"
                data-mch="${esc(c.mch_id || "")}"
                data-name="${esc(c.name || "")}"
                data-search="${esc(`${c.name || ""} ${c.mch_id || ""} ${c.server_id || ""} ${c.city || ""}`.toLowerCase())}">
                ${c.is_online === true ? "🟢 " : c.is_online === false ? "⚪ " : ""}${esc(c.name)} (${esc(c.server_id || "-")}/${esc(c.mch_id)})
              </button>`
              )
              .join("")}
          </div>
        </div>`
      : "";

    resolveDrawerHtml = `
      <div class="inline-resolve-drawer${isResolveOpen ? "" : " hidden"}" data-drawer="resolve" data-qid="${esc(hq.queue_id)}">
        <div class="inline-resolve-head">
          <strong style="font-size:13px;color:#1e3a8a;">⚡ 快捷人工处理与重新识别执行（队列 #${esc(hq.queue_id)} · 写明正确指令可直接自动执行并建记忆，免去手动去银杏再做一遍）</strong>
          ${suggestedTpl ? `<span class="small muted">泛化模板：<code>${esc(suggestedTpl)}</code></span>` : ""}
        </div>

        <div class="reprocess-box iqr-reprocess-box">
          <div class="reprocess-box-head">
            <strong style="font-size:12.5px;color:#312e81;">✍️ 写出正确处理方式 / 修正指令（直接改写后自动重新识别并执行）</strong>
            <button type="button" class="btn btn-chip btn-xs iqr-btn-preview">👁️ 预览重新识别</button>
          </div>
          <textarea class="iqr-corrected-text" rows="2" placeholder="直接写出正确处理指令，如：26001386 扣1288网费 / 26001386 清空网费 / 26821989 核销2张50券补100 / 26001386 补一张4小时券（留空则沿用客户原文）">${esc(t.content_preview || "")}</textarea>
          <div class="reprocess-preview-bar iqr-preview-bar">
            <span class="small muted">输入或修改上方指令、点选门店/意图后，这里会实时显示重新识别出的门店、银杏动作与回复话术</span>
          </div>
        </div>

        ${candsHtml}
        <div class="field-row-2">
          <label class="field">
            <span>处理方式（决定生成哪种记忆）</span>
            <select class="iqr-mode">
              <option value="bind_store" ${defaultMode === "bind_store" ? "selected" : ""}>识别并绑定门店（同人 + 同店关键词记忆）</option>
              <option value="bind_intent" ${defaultMode === "bind_intent" ? "selected" : ""}>改判业务意图（支持多选复合流记忆）</option>
              <option value="direct_reply">设为固定回复（相似问题下次自动直回）</option>
              <option value="ignore_sender">忽略该发件人（同事/机器人记忆）</option>
              <option value="ignore_case">忽略此类消息（相似模板静默忽略）</option>
            </select>
          </label>
          <label class="field">
            <span>记忆生效范围</span>
            <select class="iqr-scope">
              <option value="group" selected>仅当前群 / 所属连锁（推荐）</option>
              <option value="global">全局所有群生效</option>
            </select>
          </label>
        </div>

        <div class="iqr-intent-wrap">${intentPickerHtml}</div>

        <div class="field-row-3 iqr-store-fields">
          <label class="field">
            <span>服务器 ID (server_id)</span>
            <input type="text" class="iqr-srv" value="${esc(st.status === "matched" ? st.server_id || "" : "")}" placeholder="如 73703 或 36294" />
          </label>
          <label class="field">
            <span>精确商户 ID (mch_id)</span>
            <input type="text" class="iqr-mch" value="${esc(st.status === "matched" ? st.mch_id || "" : "")}" placeholder="如 74519 或 67264" />
          </label>
          <label class="field">
            <span>正确门店名称</span>
            <input type="text" class="iqr-sname" value="${esc(st.status === "matched" ? st.store_name || "" : "")}" placeholder="如 云小样电竞（东湖店）" />
          </label>
        </div>

        <label class="field iqr-reply-field hidden">
          <span>固定标准回复文案（下次遇到相似问题自动直接回复）</span>
          <textarea class="iqr-reply" rows="2" placeholder="例如：您好，签到仅限网费上机可在后台活动设置中开启..."></textarea>
        </label>

        <div class="field-row-2">
          <label class="field">
            <span>同店/相似触发关键词（逗号分隔，留空自动提取）</span>
            <input type="text" class="iqr-kws" value="${esc(suggestedKws)}" placeholder="如 虎猫店, 富民店" />
          </label>
          <label class="field">
            <span>人工备注（便于团队复盘）</span>
            <input type="text" class="iqr-note" placeholder="如 虎猫店旧备注实际为云小样东湖店" />
          </label>
        </div>

        <div class="item-card-head" style="flex-wrap:wrap;gap:8px;">
          <div class="item-card-head-left small">
            <label class="check-inline"><input type="checkbox" class="iqr-rem-sender" checked /><span>记住此人门店</span></label>
            <label class="check-inline"><input type="checkbox" class="iqr-rem-kw" checked /><span>记住分店关键词</span></label>
            <label class="check-inline"><input type="checkbox" class="iqr-rem-case" checked /><span>记住相似消息模式</span></label>
          </div>
          <div class="item-card-actions" style="flex-wrap:wrap;gap:6px;">
            <button type="button" class="btn btn-secondary btn-xs iqr-just-done" data-qid="${esc(hq.queue_id)}">仅标记完成</button>
            <button type="button" class="btn btn-secondary btn-xs iqr-submit" data-qid="${esc(hq.queue_id)}">仅建记忆归档</button>
            <button type="button" class="btn btn-primary btn-xs iqr-reprocess-brake" data-qid="${esc(hq.queue_id)}">🔄 建记忆并重新识别填表（先刹车）</button>
            <button type="button" class="btn-confirm-exec btn-xs iqr-reprocess-exec" data-qid="${esc(hq.queue_id)}">🚀 建记忆并重新识别直接执行</button>
          </div>
        </div>
      </div>
    `;
  }

  // Expandable Playwright simulation timeline (preserves manual expand across 5s auto-refresh)
  const isStepsOpen = defaultExpand || (traceKey && state.expandedStepHashes.has(traceKey));
  const isJsonOpen = !!(traceKey && state.expandedJsonHashes.has(traceKey));
  const totalBrowserSteps = steps.reduce((acc, s) => acc + ((s.browser_steps || []).length), 0);
  const browserDrawerHtml = totalBrowserSteps
    ? `
      <div class="trace-drawer${isStepsOpen ? "" : " hidden"}" data-drawer="steps">
        ${steps
          .filter((s) => (s.browser_steps || []).length > 0)
          .map(
            (s) => `
          <div class="bp-flow-block">
            <div class="bp-flow-head">
              <span>${esc(s.icon || "⚡")} ${steps.length > 1 ? `第 ${s.step_no}/${s.total_steps} 步 · ` : ""}${esc(s.title)} — 银杏后台逐行拟执行轨迹（共 ${s.browser_steps.length} 步，影子模式未真实触发）</span>
              <span class="pill pill-amber">页面: ${esc(s.target_page)}</span>
            </div>
            ${s.summary ? `<div class="small muted">拟执行摘要：${esc(s.summary)}</div>` : ""}
            <div class="bp-timeline">
              ${s.browser_steps.map(renderBrowserStepRow).join("")}
            </div>
          </div>`
          )
          .join("")}
      </div>
    `
    : "";

  const jsonDrawerHtml = `
    <div class="trace-drawer${isJsonOpen ? "" : " hidden"}" data-drawer="json">
      <pre class="code-box" style="max-height:320px;overflow:auto;">${esc(JSON.stringify(t.raw_audit || t, null, 2))}</pre>
    </div>
  `;

  const footerHtml = `
    <div class="trace-footer-bar">
      <div class="small muted">
        ${t.decision_reason ? `AI 判定说明：${esc(t.decision_reason)}` : esc(t.reason || "")}
      </div>
      <div class="item-card-actions">
        ${
          totalBrowserSteps
            ? `<button type="button" class="btn btn-chip btn-xs trace-toggle-btn" data-target="steps">${isStepsOpen ? "收起" : "展开"}银杏后台逐行操作明细 (${totalBrowserSteps}步)</button>`
            : ""
        }
        <button type="button" class="btn btn-secondary btn-xs trace-toggle-btn" data-target="json">${isJsonOpen ? "收起 JSON" : "底层 JSON"}</button>
      </div>
    </div>
  `;

  const hqId = (hq && hq.queue_id) ? String(hq.queue_id) : "";
  const isSelected = !compact && !!(traceKey && state.selectedShadowHashes.has(traceKey));
  const isBrakeReady = t.outcome_kind === "awaiting_confirm" && !!(hq && !hq.resolved && hq.queue_id);
  const selectBoxHtml = !compact && traceKey
    ? `<label class="vt-select-wrap" title="勾选以批量操作"><input type="checkbox" class="vt-select-chk" data-hash="${esc(traceKey)}" data-qid="${esc(hqId)}" data-brake="${isBrakeReady ? "1" : "0"}" ${isSelected ? "checked" : ""} /></label>`
    : "";

  return `
    <article class="trace-card kind-${esc(t.outcome_kind)}${t.is_composite ? " is-composite" : ""}${isSelected ? " is-selected" : ""}" data-trace-key="${esc(traceKey)}" data-qid="${esc(hqId)}" data-brake="${isBrakeReady ? "1" : "0"}">
      <div class="trace-head">
        <div class="trace-head-left">
          ${selectBoxHtml}
          <span class="pill ${statusCls}">${esc(statusLabel)}</span>
          ${t.is_composite ? `<span class="pill pill-purple">${steps.length}步复合工作流</span>` : ""}
          ${t.memory_hit ? `<span class="pill pill-purple">🧠 命中记忆</span>` : ""}
          <span class="trace-group-name">${esc(t.session_name || "未知群")}</span>
          ${t.sender_name ? `<span class="trace-sender-chip">${esc(t.sender_name)}</span>` : ""}
        </div>
        <div class="trace-head-right">
          ${t.rowid ? `<span>#${esc(t.rowid)}</span>` : ""}
          <span>引擎: <strong>${esc(providerLabel)}</strong></span>
          ${confStr ? `<span>置信度: <strong>${esc(confStr)}</strong></span>` : ""}
          <span>${esc(formatLocalTime(t.created_at))}</span>
        </div>
      </div>

      <div class="trace-pipeline${compact ? " compact" : ""}">
        ${stage1Html}
        <div class="trace-arrow">➔</div>
        ${stage2Html}
        <div class="trace-arrow">➔</div>
        ${stage3Html}
        <div class="trace-arrow">➔</div>
        ${stage4Html}
      </div>

      ${footerHtml}
      ${resolveDrawerHtml}
      ${browserDrawerHtml}
      ${jsonDrawerHtml}
    </article>
  `;
}

function bindTraceCardEvents(container) {
  if (!container) return;
  container.querySelectorAll(".vt-select-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const hash = e.target.dataset.hash || "";
      const card = e.target.closest(".trace-card");
      if (!hash) return;
      if (e.target.checked) {
        state.selectedShadowHashes.add(hash);
        card?.classList.add("is-selected");
      } else {
        state.selectedShadowHashes.delete(hash);
        card?.classList.remove("is-selected");
      }
      updateShadowBatchBar();
    });
  });
  container.querySelectorAll(".trace-toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = btn.closest(".trace-card");
      const key = (card && card.dataset.traceKey) || "";
      const target = btn.dataset.target;
      const drawer = card && card.querySelector(`[data-drawer="${target}"]`);
      if (!drawer) return;
      const willOpen = drawer.classList.contains("hidden");
      drawer.classList.toggle("hidden", !willOpen);
      if (key) {
        const set =
          target === "steps"
            ? state.expandedStepHashes
            : target === "resolve"
              ? state.expandedResolveHashes
              : state.expandedJsonHashes;
        if (willOpen) set.add(key);
        else set.delete(key);
      }
      if (target === "steps") {
        btn.textContent = btn.textContent.replace(/^(展开|收起)/, willOpen ? "收起" : "展开");
      } else if (target === "json") {
        btn.textContent = willOpen ? "收起 JSON" : "底层 JSON";
      } else if (target === "resolve") {
        btn.textContent = willOpen ? "收起快捷处理面板" : "⚡ 快捷处理 / 选店建记忆";
      }
    });
  });

  // One-click instant resolve buttons right inside Stage 4
  const runQuickResolve = async (qid, traceKey, payload, successFallback) => {
    try {
      const res = await api(`/api/human-queue/${qid}/resolve`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (traceKey) state.expandedResolveHashes.delete(traceKey);
      const cnt = res.memory_count || 0;
      const summary = (res.created_memories || [])
        .map((m) => (MEMORY_TYPE_META[m.memory_type]?.label || m.memory_type))
        .join(" + ");
      showToast(cnt ? `已快捷处理并生成 ${cnt} 条记忆：${summary}` : successFallback, "ok");
      state.lastShadowSignature = "";
      if (state.activeTab === "shadow") await loadShadowFeed(false);
      loadOverview();
    } catch (err) {
      showToast(err.message, "err");
    }
  };

  container.querySelectorAll(".trace-confirm-exec").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const qid = btn.dataset.qid;
      const summary = btn.dataset.summary || "当前银杏操作";
      if (!confirm(`⚠️ 确认要在【银杏真实后台】立即执行以下操作？\n\n${summary}\n\n（仅执行银杏后台操作，不会向企微群自动发言）`)) {
        return;
      }
      const origTxt = btn.textContent;
      btn.disabled = true;
      btn.textContent = "⏳ 正在银杏后台真实执行...";
      try {
        const res = await api(`/api/human-queue/${qid}/confirm-execute`, { method: "POST" });
        if (res.ok) {
          showToast(res.message || "银杏后台已真实执行完成！", "ok");
          state.lastShadowSignature = "";
          if (state.activeTab === "shadow") await loadShadowFeed(false);
          loadOverview();
        } else {
          showToast(res.reason || "执行失败", "err");
          btn.disabled = false;
          btn.textContent = origTxt;
        }
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
        btn.textContent = origTxt;
      }
    });
  });

  container.querySelectorAll(".trace-quick-op").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const card = btn.closest(".trace-card");
      const key = (card && card.dataset.traceKey) || "";
      const qid = btn.dataset.qid;
      const op = btn.dataset.op;
      btn.disabled = true;
      if (op === "just_resolve") {
        await runQuickResolve(qid, key, { resolution_mode: "just_resolve" }, "已标记处理完成");
      } else if (op === "ignore_case") {
        await runQuickResolve(
          qid,
          key,
          { resolution_mode: "ignore_case", scope: "group", remember_similar_case: true },
          "已忽略此类相似消息"
        );
      } else if (op === "ignore_sender") {
        await runQuickResolve(
          qid,
          key,
          { resolution_mode: "ignore_sender", scope: "group" },
          "已将此发件人加入忽略记忆"
        );
      }
      btn.disabled = false;
    });
  });

  // One-click copy quick-reply phrase button on completed cards
  container.querySelectorAll(".trace-copy-reply").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const txt = btn.dataset.reply || "";
      if (!txt) return;
      try {
        await navigator.clipboard.writeText(txt);
        showToast(`已复制回复话术：「${txt}」`, "ok");
      } catch {
        showToast(`请手动复制：「${txt}」`, "ok");
      }
    });
  });

  // Inline full resolve drawer bindings
  container.querySelectorAll(".inline-resolve-drawer").forEach((drawer) => {
    const card = drawer.closest(".trace-card");
    const key = (card && card.dataset.traceKey) || "";
    const qid = drawer.dataset.qid;
    const modeSel = drawer.querySelector(".iqr-mode");
    const storeFields = drawer.querySelector(".iqr-store-fields");
    const replyField = drawer.querySelector(".iqr-reply-field");
    const intentWrap = drawer.querySelector(".iqr-intent-wrap");
    const reprocessBox = drawer.querySelector(".iqr-reprocess-box");
    const brakeBtn = drawer.querySelector(".iqr-reprocess-brake");
    const execBtn = drawer.querySelector(".iqr-reprocess-exec");
    const correctedEl = drawer.querySelector(".iqr-corrected-text");
    const previewBar = drawer.querySelector(".iqr-preview-bar");
    const intentPicker = bindIntentMultiPicker(drawer);
    let intentManuallyEdited = false;

    const buildReprocessPayload = (execMode) => {
      const kws = drawer
        .querySelector(".iqr-kws")
        .value.split(/[,，、|]+/)
        .map((x) => x.trim())
        .filter(Boolean);
      return {
        resolution_mode: modeSel.value,
        scope: drawer.querySelector(".iqr-scope").value,
        server_id: drawer.querySelector(".iqr-srv").value.trim(),
        mch_id: drawer.querySelector(".iqr-mch").value.trim(),
        store_name: drawer.querySelector(".iqr-sname").value.trim(),
        intent: intentPicker.getIntentStr(),
        intents: intentPicker.getIntents(),
        reply_template: drawer.querySelector(".iqr-reply").value.trim(),
        custom_keywords: kws,
        remember_sender_store: drawer.querySelector(".iqr-rem-sender").checked,
        remember_keyword_store: drawer.querySelector(".iqr-rem-kw").checked,
        remember_similar_case: drawer.querySelector(".iqr-rem-case").checked,
        note: drawer.querySelector(".iqr-note").value.trim(),
        corrected_text: (correctedEl?.value || "").trim(),
        execute_mode: execMode,
        save_memory: true,
        use_llm_fallback: execMode !== "preview",
        intent_manually_edited: intentManuallyEdited,
      };
    };

    const renderReprocessPreview = (res) => {
      if (!previewBar) return;
      const storeTxt = res.store?.store_name
        ? `${res.store.store_name}${res.store.mch_id ? ` (${res.store.mch_id})` : ""}`
        : "未确定门店";
      const actsHtml = (res.actions || [])
        .map((a, i) => {
          const f = a.fields || {};
          const parts = [];
          if (f.uid) parts.push(`ID:${f.uid}`);
          if (f.money) parts.push(`${String(f.money).startsWith("-") ? "" : "+"}${f.money}元`);
          if (f.coupon_name) parts.push(`发「${f.coupon_name}」×${f.quantity || 1}`);
          if (f.coupon_keyword) parts.push(`核销「${f.coupon_keyword}」×${f.quantity || 1}`);
          if (f.target_level) parts.push(`等级→${f.target_level}`);
          if (f.points_delta) parts.push(`积分${f.points_delta}`);
          if (f.target_points != null && f.target_points !== "") parts.push(`积分=${f.target_points}`);
          if (f.clear_scope) parts.push(`范围:${f.clear_scope}`);
          if (f.deduct_keyword) parts.push(`抵扣券:${f.deduct_keyword}`);
          return `<span class="pill pill-purple" style="font-size:11px;padding:2px 7px;">${i + 1}. ${esc(a.title || a.intent)}${parts.length ? ` (${esc(parts.join(" · "))})` : ""}</span>`;
        })
        .join(" ➔ ");
      if (res.ok) {
        previewBar.className = "reprocess-preview-bar iqr-preview-bar is-ok";
        previewBar.innerHTML = `
          <div><strong>✅ 已识别可执行：</strong>门店【${esc(storeTxt)}】</div>
          <div style="margin-top:4px;display:flex;gap:5px;flex-wrap:wrap;align-items:center;">${actsHtml}</div>
          ${res.suggested_reply ? `<div class="small" style="margin-top:4px;color:#065f46;">💬 执行后对应话术：<strong>「${esc(res.suggested_reply)}」</strong></div>` : ""}
        `;
      } else {
        previewBar.className = "reprocess-preview-bar iqr-preview-bar is-warn";
        previewBar.innerHTML = `
          <div><strong>⚠️ ${esc(res.reason || "暂无法直接执行")}</strong></div>
          ${actsHtml ? `<div style="margin-top:4px;display:flex;gap:5px;flex-wrap:wrap;">${actsHtml}</div>` : ""}
        `;
      }
    };

    let previewTimer = null;
    const triggerPreview = async (useLlm = false) => {
      if (!previewBar) return;
      const p = buildReprocessPayload("preview");
      p.use_llm_fallback = useLlm;
      try {
        const res = await api(`/api/human-queue/${qid}/reprocess`, {
          method: "POST",
          body: JSON.stringify(p),
        });
        renderReprocessPreview(res);
      } catch (err) {
        previewBar.className = "reprocess-preview-bar iqr-preview-bar is-warn";
        previewBar.textContent = `预览失败：${err.message}`;
      }
    };
    const schedulePreview = () => {
      clearTimeout(previewTimer);
      previewTimer = setTimeout(() => triggerPreview(false), 320);
    };

    const syncVis = () => {
      const m = modeSel.value;
      const hideAction = m === "ignore_sender" || m === "ignore_case" || m === "direct_reply";
      storeFields.classList.toggle("hidden", hideAction);
      replyField.classList.toggle("hidden", m !== "direct_reply");
      if (intentWrap) intentWrap.classList.toggle("hidden", hideAction);
      if (reprocessBox) reprocessBox.classList.toggle("hidden", hideAction);
      if (brakeBtn) brakeBtn.classList.toggle("hidden", hideAction);
      if (execBtn) execBtn.classList.toggle("hidden", hideAction);
    };
    syncVis();
    modeSel.addEventListener("change", syncVis);

    correctedEl?.addEventListener("input", () => {
      intentManuallyEdited = false;
      schedulePreview();
    });
    drawer.querySelector(".iqr-mch")?.addEventListener("input", schedulePreview);
    drawer.querySelectorAll(".intent-chip-btn, .intent-clear-btn").forEach((b) => {
      b.addEventListener("click", () => {
        intentManuallyEdited = true;
        setTimeout(() => triggerPreview(false), 40);
      });
    });
    drawer.querySelector(".iqr-btn-preview")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = "⏳ 识别中...";
      await triggerPreview(true);
      btn.disabled = false;
      btn.textContent = "👁️ 预览重新识别";
    });

    const filterInp = drawer.querySelector(".iqr-cand-filter");
    if (filterInp) {
      filterInp.addEventListener("input", () => {
        const kw = filterInp.value.trim().toLowerCase();
        drawer.querySelectorAll(".iqr-cand-btn").forEach((b) => {
          b.classList.toggle("hidden", !!kw && !(b.dataset.search || "").includes(kw));
        });
      });
    }

    drawer.querySelectorAll(".iqr-cand-btn").forEach((b) => {
      b.addEventListener("click", () => {
        drawer.querySelectorAll(".iqr-cand-btn").forEach((x) => x.classList.remove("selected"));
        b.classList.add("selected");
        drawer.querySelector(".iqr-srv").value = b.dataset.srv || "";
        drawer.querySelector(".iqr-mch").value = b.dataset.mch || "";
        drawer.querySelector(".iqr-sname").value = b.dataset.name || "";
        triggerPreview(false);
      });
    });

    const runReprocess = async (execMode, btnEl) => {
      const p = buildReprocessPayload(execMode);
      if (execMode === "execute") {
        // Quick preview first so confirm dialog shows exact store & actions!
        let prevRes = null;
        try {
          prevRes = await api(`/api/human-queue/${qid}/reprocess`, {
            method: "POST",
            body: JSON.stringify({ ...p, execute_mode: "preview", use_llm_fallback: true }),
          });
          renderReprocessPreview(prevRes);
        } catch (err) {
          showToast(err.message, "err");
          return;
        }
        if (!prevRes || !prevRes.ok) {
          showToast(prevRes?.reason || "修正指令尚未识别完整，请先核对黄色提示", "err");
          return;
        }
        const actSummary = (prevRes.actions || [])
          .map((a, i) => `${i + 1}. ${a.title || a.intent} (${JSON.stringify(a.fields || {})})`)
          .join("\n");
        if (
          !confirm(
            `⚠️ 确认保存长期记忆并立即在【银杏真实后台】执行以下修正后的操作？\n\n门店：${prevRes.store?.store_name || "-"} (${prevRes.store?.mch_id || "-"})\n${actSummary}\n\n执行后对应话术：「${prevRes.suggested_reply || "好了"}」\n（仅执行银杏后台操作，不会自动发企微群消息）`
          )
        ) {
          return;
        }
      }
      const origTxt = btnEl.textContent;
      btnEl.disabled = true;
      btnEl.textContent = execMode === "brake" ? "⏳ 正在重新识别并填表刹车..." : "⏳ 正在建记忆并真实执行到银杏...";
      try {
        const res = await api(`/api/human-queue/${qid}/reprocess`, {
          method: "POST",
          body: JSON.stringify(p),
        });
        if (res.ok) {
          if (key) state.expandedResolveHashes.delete(key);
          showToast(res.message || "重新识别并处理完成！", "ok");
          state.lastShadowSignature = "";
          if (state.activeTab === "shadow") await loadShadowFeed(false);
          loadOverview();
        } else {
          renderReprocessPreview(res);
          showToast(res.reason || "重新识别执行失败", "err");
          btnEl.disabled = false;
          btnEl.textContent = origTxt;
        }
      } catch (err) {
        showToast(err.message, "err");
        btnEl.disabled = false;
        btnEl.textContent = origTxt;
      }
    };

    brakeBtn?.addEventListener("click", (e) => runReprocess("brake", e.currentTarget));
    execBtn?.addEventListener("click", (e) => runReprocess("execute", e.currentTarget));

    drawer.querySelector(".iqr-just-done")?.addEventListener("click", async () => {
      await runQuickResolve(qid, key, { resolution_mode: "just_resolve" }, "已标记处理完成（未建记忆）");
    });

    drawer.querySelector(".iqr-submit")?.addEventListener("click", async (e) => {
      const mode = modeSel.value;
      const mch = drawer.querySelector(".iqr-mch").value.trim();
      const pickedIntents = intentPicker.getIntents();
      const intent = intentPicker.getIntentStr();
      const reply = drawer.querySelector(".iqr-reply").value.trim();
      if (mode === "bind_store" && !mch) {
        showToast("请先点选候选门店或填写精确商户ID (mch_id)", "err");
        return;
      }
      if (mode === "bind_intent" && !pickedIntents.length) {
        showToast("请至少点选 1 个正确的业务动作意图（支持多选复合流）", "err");
        return;
      }
      if (mode === "direct_reply" && !reply) {
        showToast("请填写固定标准回复文案", "err");
        return;
      }
      const kws = drawer
        .querySelector(".iqr-kws")
        .value.split(/[,，、|]+/)
        .map((x) => x.trim())
        .filter(Boolean);
      const payload = {
        resolution_mode: mode,
        scope: drawer.querySelector(".iqr-scope").value,
        server_id: drawer.querySelector(".iqr-srv").value.trim(),
        mch_id: mch,
        store_name: drawer.querySelector(".iqr-sname").value.trim(),
        intent,
        intents: pickedIntents,
        reply_template: reply,
        custom_keywords: kws,
        remember_sender_store: drawer.querySelector(".iqr-rem-sender").checked,
        remember_keyword_store: drawer.querySelector(".iqr-rem-kw").checked,
        remember_similar_case: drawer.querySelector(".iqr-rem-case").checked,
        note: drawer.querySelector(".iqr-note").value.trim(),
      };
      e.currentTarget.disabled = true;
      await runQuickResolve(qid, key, payload, "已快捷处理完成");
      e.currentTarget.disabled = false;
    });
  });

  container.querySelectorAll(".trace-goto-human").forEach((btn) => {
    btn.addEventListener("click", () => switchTab("logs"));
  });
}

async function loadOverviewShadowPreview() {
  const wrap = document.getElementById("overviewShadowPreview");
  if (!wrap) return;
  try {
    const data = await api("/api/shadow-feed?status=shadow_ready&limit=3&hide_llm_offline=true");
    const traces = data.traces || [];
    if (!traces.length) {
      wrap.innerHTML = `<div class="small muted">暂无影子推演完成记录，点击「启动影子试跑」后将实时展示每条消息的完整操作流。</div>`;
      return;
    }
    wrap.innerHTML = `
      <div class="ov-shadow-preview-head">
        <strong style="font-size:13.5px;">最近 3 条影子实况拟操作预览（点击可查看完整银杏逐行步骤）</strong>
        <button type="button" class="btn btn-chip btn-xs" id="btnOvOpenAllShadow">查看全部 ${esc((data.counts && data.counts.shadow_ready) || traces.length)} 条 →</button>
      </div>
      <div class="ov-shadow-mini-grid">
        ${traces.map((t) => renderVisualTraceCard(t, { compact: true, defaultExpandSteps: false })).join("")}
      </div>
    `;
    bindTraceCardEvents(wrap);
    wrap.querySelector("#btnOvOpenAllShadow")?.addEventListener("click", () => switchTab("shadow"));
  } catch {
    wrap.innerHTML = "";
  }
}

function getSelectedShadowMeta() {
  const traces = (state.shadowFeed && state.shadowFeed.traces) || [];
  const hashes = [];
  const queueIds = [];
  let brakeCount = 0;
  let unresolvedHumanCount = 0;
  traces.forEach((t) => {
    const key = t.msg_hash || "";
    if (key && state.selectedShadowHashes.has(key)) {
      hashes.push(key);
      const hq = t.human_queue || {};
      if (hq.queue_id) {
        queueIds.push(Number(hq.queue_id));
        if (!hq.resolved) {
          unresolvedHumanCount++;
          if (t.outcome_kind === "awaiting_confirm") brakeCount++;
        }
      }
    }
  });
  return { hashes, queueIds, brakeCount, unresolvedHumanCount, totalVisible: traces.length };
}

function updateShadowBatchBar() {
  const bar = document.getElementById("shadowBatchBar");
  if (!bar) return;
  const meta = getSelectedShadowMeta();
  const count = meta.hashes.length;
  bar.classList.toggle("has-selection", count > 0);

  const badge = document.getElementById("shadowSelectedBadge");
  if (badge) {
    badge.textContent = `已勾选 ${count} 条`;
    badge.className = `pill ${count > 0 ? "pill-blue" : "pill-gray"}`;
  }
  const pauseHint = document.getElementById("shadowPauseHint");
  if (pauseHint) pauseHint.classList.toggle("hidden", count === 0);

  const selAllBtn = document.getElementById("btnShadowSelectAll");
  if (selAllBtn) selAllBtn.textContent = `☑ 全选本页 (${meta.totalVisible})`;

  const setDis = (id, dis) => {
    const el = document.getElementById(id);
    if (el) el.disabled = dis;
  };
  setDis("btnShadowBatchResolve", meta.unresolvedHumanCount === 0);
  setDis("btnShadowBatchIgnoreCase", meta.unresolvedHumanCount === 0);
  setDis("btnShadowBatchIgnoreSender", count === 0);
  setDis("btnShadowBatchDelete", count === 0);

  const execBtn = document.getElementById("btnShadowBatchConfirmExec");
  if (execBtn) {
    execBtn.disabled = meta.brakeCount === 0;
    execBtn.textContent = meta.brakeCount > 0 ? `🚀 批量确认提交银杏 (${meta.brakeCount})` : "🚀 批量确认提交银杏";
  }
}

async function runShadowBatchAction(action) {
  const meta = getSelectedShadowMeta();
  if (!meta.hashes.length) {
    showToast("请先勾选至少一条记录", "err");
    return;
  }
  const labelMap = {
    resolve: `将已勾选的 ${meta.unresolvedHumanCount} 条待人工记录批量标记完成？`,
    ignore_case: `将已勾选的 ${meta.unresolvedHumanCount} 条待人工记录批量归档并生成「忽略此类」记忆？`,
    ignore_sender: `将已勾选的 ${meta.hashes.length} 条记录对应发件人批量加入「忽略发件人（同事/机器人）」记忆？`,
    confirm_execute: `⚠️ 确认要将已勾选的 ${meta.brakeCount} 条「实机刹车待提交」工单立即真提交到银杏后台吗？（不会向企微发消息）`,
    delete: `确认永久删除已勾选的 ${meta.hashes.length} 条记录？（不影响已保存的长期记忆）`,
  };
  if (!window.confirm(labelMap[action] || "确认执行批量操作？")) return;

  const btns = document.querySelectorAll("#shadowBatchBar .shadow-batch-btn");
  btns.forEach((b) => (b.disabled = true));
  try {
    const res = await api("/api/shadow-feed/batch", {
      method: "POST",
      body: JSON.stringify({
        action,
        msg_hashes: meta.hashes,
        queue_ids: meta.queueIds,
      }),
    });
    showToast(res.message || "批量操作已完成", res.ok === false ? "err" : "ok");
    state.selectedShadowHashes.clear();
    state.lastShadowSignature = "";
    await loadShadowFeed(false);
    loadOverview().catch(() => {});
  } catch (err) {
    showToast(err.message, "err");
  } finally {
    updateShadowBatchBar();
  }
}

async function runShadowClearScope() {
  const scope = document.getElementById("shadowClearScope")?.value || "resolve_all_pending";
  const confirmMap = {
    resolve_all_pending: "确认一键归档全部待处理人工记录？（历史日志与长期记忆均保留）",
    ignored: "确认清空全部「0ms 静默忽略」历史记录？（长期记忆保留）",
    llm_offline: "确认清空全部「本地模型离线 (WinError 10061)」报错记录？",
    need_human: "确认清空全部「风控/歧义转人工」历史记录及对应队列？（长期记忆保留）",
    shadow_ready: "确认清空全部「影子推演完成」历史记录？（长期记忆保留）",
    all: "⚠️ 确认清空全部影子实况与消息历史？（所有已学习的长期记忆会完整保留）",
  };
  if (!window.confirm(confirmMap[scope] || "确认执行清空？")) return;

  const btn = document.getElementById("btnShadowClearScope");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/shadow-feed/clear", {
      method: "POST",
      body: JSON.stringify({ scope }),
    });
    showToast(res.message || "清空完成");
    state.selectedShadowHashes.clear();
    state.lastShadowSignature = "";
    await loadShadowFeed(false);
    loadOverview().catch(() => {});
  } catch (err) {
    showToast(err.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function loadShadowFeed(silent = false) {
  // Never disturb a user who is actively typing inside an open inline quick-resolve panel or selecting cards for batch action
  if (silent && (state.expandedResolveHashes.size > 0 || state.selectedShadowHashes.size > 0)) {
    return;
  }
  const filter = state.shadowFilter || "shadow_ready";
  const subfilter = state.shadowSubfilter || "all";
  const isComposite = filter === "composite";
  const statusParam = isComposite ? "shadow_ready" : filter;
  const q = (document.getElementById("shadowSearchInput")?.value || "").trim();
  const intentVal = (document.getElementById("shadowIntentSelect")?.value || "").trim();
  const sinceMinutes = Number(document.getElementById("shadowTimeSelect")?.value || 0);
  const limit = Number(document.getElementById("shadowLimitSelect")?.value || 30);
  const hideOffline = !!document.getElementById("chkShadowHideOffline")?.checked;
  const expandAll = !!document.getElementById("chkShadowExpandAll")?.checked;
  const onlyUnresolved = !!document.getElementById("chkShadowOnlyUnresolved")?.checked;

  const params = new URLSearchParams({
    status: statusParam,
    limit: String(limit),
    composite_only: isComposite ? "true" : "false",
    hide_llm_offline: hideOffline ? "true" : "false",
    only_unresolved: onlyUnresolved ? "true" : "false",
    subfilter,
  });
  if (q) params.set("q", q);
  if (intentVal) params.set("intent", intentVal);
  if (sinceMinutes > 0) params.set("since_minutes", String(sinceMinutes));

  const reqSeq = (state.shadowFeedReqSeq = (state.shadowFeedReqSeq || 0) + 1);
  // Immediately reflect clicked tile/chip so rapid switching feels instant
  if (!silent) {
    document.querySelectorAll("#shadowFilterGrid .sf-tile").forEach((tile) => {
      tile.classList.toggle("active", tile.dataset.sfFilter === filter);
    });
    document.querySelectorAll("#shadowQuickChips .sq-chip").forEach((chip) => {
      chip.classList.toggle("active", chip.dataset.subfilter === subfilter);
    });
  }

  const listEl = document.getElementById("shadowFeedList");
  if (!silent && listEl && !state.shadowFeed) {
    listEl.innerHTML = `<div class="card empty-state">正在加载影子实况操作流...</div>`;
  }

  const data = await api(`/api/shadow-feed?${params.toString()}`);
  if (reqSeq !== state.shadowFeedReqSeq) return;
  state.shadowFeed = data;

  // Prune any selected hashes that are no longer in the current visible page
  const visibleHashSet = new Set((data.traces || []).map((t) => t.msg_hash).filter(Boolean));
  for (const h of [...state.selectedShadowHashes]) {
    if (!visibleHashSet.has(h)) state.selectedShadowHashes.delete(h);
  }

  // Update Hero status
  const lst = data.listener || {};
  const loc = data.local_llm || {};
  const dot = document.getElementById("shadowLiveDot");
  const titleEl = document.getElementById("shadowLiveTitle");
  const startBtn = document.getElementById("btnShadowStart");
  const stopBtn = document.getElementById("btnShadowStop");
  if (dot) dot.classList.toggle("running", !!lst.running);
  if (titleEl) {
    const modelStr =
      loc.server_running && loc.loaded_count > 0
        ? ` · 本地视觉模型 ${(loc.loaded_models[0]?.identifier || "已就绪")}`
        : loc.installed
          ? " · 本地模型未加载"
          : "";
    titleEl.textContent = lst.running
      ? `影子监听运行中 (PID=${lst.pid})${modelStr}`
      : `影子监听已停止${modelStr}`;
  }
  if (startBtn) startBtn.classList.toggle("hidden", !!lst.running);
  if (stopBtn) stopBtn.classList.toggle("hidden", !lst.running);

  const modeBadge = document.getElementById("shadowModeBadge");
  if (modeBadge) {
    modeBadge.textContent = data.shadow_mode ? "影子模式 · 绝不发企微" : "正式发送模式";
    modeBadge.className = `pill ${data.shadow_mode ? "pill-amber" : "pill-green"}`;
  }
  const webBadge = document.getElementById("shadowWebBadge");
  const isApiFirst = data.execution_engine === "api_first";
  if (webBadge) {
    if (data.shadow_skip_web_browser) {
      webBadge.textContent = "银杏纯推演 · 0 真实写入";
    } else if (isApiFirst) {
      webBadge.textContent = data.dry_run_writes
        ? "⚡ API直连·浏览器兜底（提交前刹车）"
        : "⚡ API直连·浏览器兜底（自动真提交）";
    } else {
      webBadge.textContent = data.dry_run_writes
        ? "🌐 浏览器联动（提交前刹车）"
        : "🌐 浏览器联动（自动真提交）";
    }
  }
  const chkApi = document.getElementById("chkQuickApiMode");
  const chkBrake = document.getElementById("chkQuickBrake");
  const chkShadow = document.getElementById("chkQuickShadow");
  const chkLiveWeb = document.getElementById("chkQuickYinxingLive");
  const chkQuote = document.getElementById("chkQuickQuoteReply");
  if (chkApi) chkApi.checked = isApiFirst;
  if (chkBrake) chkBrake.checked = !!data.dry_run_writes;
  if (chkShadow) chkShadow.checked = !!data.shadow_mode;
  if (chkLiveWeb) chkLiveWeb.checked = !data.shadow_skip_web_browser;
  if (chkQuote) chkQuote.checked = data.quote_original_message !== false;

  // Update Filter counts & sidebar badge
  const c = data.counts || {};
  const setTxt = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = String(val ?? 0);
  };
  setTxt("sfCntActionable", c.actionable);
  setTxt("sfCntShadowReady", c.shadow_ready);
  setTxt("sfCntComposite", c.composite);
  setTxt("sfCntNeedHuman", c.pending_human != null ? `${c.pending_human} 待处理` : c.need_human);
  setTxt("sfCntIgnored", c.ignored);
  setTxt("navShadowBadge", c.shadow_ready);

  document.querySelectorAll("#shadowFilterGrid .sf-tile").forEach((tile) => {
    tile.classList.toggle("active", tile.dataset.sfFilter === filter);
  });
  document.querySelectorAll("#shadowQuickChips .sq-chip").forEach((chip) => {
    chip.classList.toggle("active", chip.dataset.subfilter === subfilter);
  });

  const hiddenNote = document.getElementById("shadowHiddenOfflineNote");
  if (hiddenNote) {
    if (data.hidden_offline_count > 0) {
      hiddenNote.textContent = `已自动隐藏 ${data.hidden_offline_count} 条历史「本地模型离线 (WinError 10061)」报错记录，取消勾选「隐藏模型离线报错」或点上方「❌ 模型离线报错」芯片即可查看/清理。`;
      hiddenNote.classList.remove("hidden");
    } else {
      hiddenNote.classList.add("hidden");
    }
  }

  // Render visual trace cards (skip DOM re-render on silent poll if unchanged)
  const traces = data.traces || [];
  const sig =
    `${filter}|${subfilter}|${intentVal}|${sinceMinutes}|${q}|${limit}|${hideOffline}|${expandAll}|${onlyUnresolved}|` +
    traces.map((x) => `${x.msg_hash}:${x.status}:${x.updated_at}:${x.human_queue?.resolved ? 1 : 0}`).join(",");
  if (silent && sig === state.lastShadowSignature && listEl.children.length > 0) {
    updateShadowBatchBar();
    return;
  }
  state.lastShadowSignature = sig;
  if (!traces.length) {
    listEl.innerHTML = `<div class="card empty-state">当前筛选条件下暂无消息记录，切换上方筛选分类、点「↺ 重置筛选」或启动影子监听即可实时观察。</div>`;
    updateShadowBatchBar();
    return;
  }
  listEl.innerHTML = traces
    .map((t) => renderVisualTraceCard(t, { compact: false, defaultExpandSteps: expandAll }))
    .join("");
  bindTraceCardEvents(listEl);
  updateShadowBatchBar();
}

function syncShadowAutoRefresh() {
  clearInterval(state.shadowAutoTimer);
  state.shadowAutoTimer = null;
  const enabled = !!document.getElementById("chkShadowAutoRefresh")?.checked;
  if (!enabled) return;
  state.shadowAutoTimer = setInterval(() => {
    if (state.activeTab === "shadow") {
      loadShadowFeed(true).catch(() => {});
    }
  }, 5000);
}

/* ---------------- TAB 2: Reply Logic Studio ---------------- */
const QP_PRESET_SHORT = [
  { id: "qp_netfee_add", label: "补网费完成", intent: "yinxing_netfee_adjust", condition: "positive", enabled: true, phrases: ["好了", "补好了", "网费补好了"] },
  { id: "qp_netfee_deduct", label: "扣网费完成", intent: "yinxing_netfee_adjust", condition: "negative", enabled: true, phrases: ["扣好了", "好了"] },
  { id: "qp_issue_coupon", label: "发券完成", intent: "yinxing_issue_coupon", condition: "any", enabled: true, phrases: ["券发好了", "好了", "已补发"] },
  { id: "qp_cancel_coupon", label: "核销/作废券完成", intent: "yinxing_cancel_coupon", condition: "any", enabled: true, phrases: ["作废好了", "核销好了", "好了"] },
  { id: "qp_update_level", label: "修改会员等级完成", intent: "yinxing_update_level", condition: "any", enabled: true, phrases: ["改好了", "等级改好了", "好了"] },
  { id: "qp_points", label: "调整积分完成", intent: "yinxing_points_adjust", condition: "any", enabled: true, phrases: ["积分改好了", "好了"] },
  { id: "qp_clear_netfee", label: "清空网费完成", intent: "yinxing_clear_netfee", condition: "any", enabled: true, phrases: ["清好了", "网费清空了"] },
  { id: "qp_clear_treat", label: "重置请客关联完成", intent: "yinxing_clear_treat", condition: "any", enabled: true, phrases: ["请客重置好了", "好了"] },
  { id: "qp_unbind", label: "会员解绑完成", intent: "yinxing_unbind_member", condition: "any", enabled: true, phrases: ["解绑好了", "好了"] },
  { id: "qp_clear_deduct", label: "清零抵扣券完成", intent: "yinxing_clear_deduct_coupons", condition: "any", enabled: true, phrases: ["抵扣券清零了", "清好了"] },
  { id: "qp_select_clear_deduct", label: "选择清除抵扣券完成", intent: "yinxing_select_clear_deduct_coupons", condition: "any", enabled: true, phrases: ["抵扣券清好了", "好了"] },
  { id: "qp_composite", label: "多步综合操作完成", intent: "yinxing_composite", condition: "any", enabled: true, phrases: ["都处理好了", "好了"] },
  { id: "qp_default", label: "通用兜底话语", intent: "default", condition: "any", enabled: true, phrases: ["好了", "处理好了"] },
];

const QP_PRESET_DETAILED = [
  { id: "qp_netfee_add", label: "补网费完成", intent: "yinxing_netfee_adjust", condition: "positive", enabled: true, phrases: ["{uid} 补好了（+{money}元）", "好了", "补好了，请查收"] },
  { id: "qp_netfee_deduct", label: "扣网费完成", intent: "yinxing_netfee_adjust", condition: "negative", enabled: true, phrases: ["{uid} 扣好了（{money}元）", "扣好了", "已扣除，好了"] },
  { id: "qp_issue_coupon", label: "发券完成", intent: "yinxing_issue_coupon", condition: "any", enabled: true, phrases: ["{uid}「{coupon_name}」发好了，请在券包查看", "券发好了", "好了，已发券"] },
  { id: "qp_cancel_coupon", label: "核销/作废券完成", intent: "yinxing_cancel_coupon", condition: "any", enabled: true, phrases: ["{uid}「{coupon_keyword}」作废好了", "作废好了", "已核销作废"] },
  { id: "qp_update_level", label: "修改会员等级完成", intent: "yinxing_update_level", condition: "any", enabled: true, phrases: ["{uid} 已改好「{target_level}」", "改好了", "等级已改好"] },
  { id: "qp_points", label: "调整积分完成", intent: "yinxing_points_adjust", condition: "any", enabled: true, phrases: ["{uid} 积分改好了", "积分调好了", "好了"] },
  { id: "qp_clear_netfee", label: "清空网费完成", intent: "yinxing_clear_netfee", condition: "any", enabled: true, phrases: ["{uid} 网费已清空", "清好了"] },
  { id: "qp_clear_treat", label: "重置请客关联完成", intent: "yinxing_clear_treat", condition: "any", enabled: true, phrases: ["{uid} 请客重置好了", "请客关联已删除", "好了"] },
  { id: "qp_unbind", label: "会员解绑完成", intent: "yinxing_unbind_member", condition: "any", enabled: true, phrases: ["{uid} 解绑好了", "已解绑", "好了"] },
  { id: "qp_clear_deduct", label: "清零抵扣券完成", intent: "yinxing_clear_deduct_coupons", condition: "any", enabled: true, phrases: ["{uid} 抵扣券已清零", "抵扣券清好了"] },
  { id: "qp_select_clear_deduct", label: "选择清除抵扣券完成", intent: "yinxing_select_clear_deduct_coupons", condition: "any", enabled: true, phrases: ["{uid} 抵扣券清好了", "已清除"] },
  { id: "qp_composite", label: "多步综合操作完成", intent: "yinxing_composite", condition: "any", enabled: true, phrases: ["都处理好了：{summary}", "都处理好了", "好了"] },
  { id: "qp_default", label: "通用兜底话语", intent: "default", condition: "any", enabled: true, phrases: ["好了", "处理好了"] },
];

function previewQuickPhraseSample(group) {
  const first = (group.phrases || []).map((x) => String(x || "").trim()).find(Boolean) || "";
  if (!first) return "（未填写话语）";
  const isNeg = group.condition === "negative";
  const sampleVars = {
    uid: "26001386",
    money: isNeg ? "-20" : "20",
    abs_money: "20",
    coupon_name: "4小时上网券",
    coupon_keyword: "50元券",
    target_level: "黄金会员",
    store_name: "星美电竞(万象店)",
    store_keyword: "万象店",
    quantity: "1",
    op_result: "操作成功",
    summary: "会员 26001386 补扣网费 20 元",
  };
  return first
    .replace(/\{(\w+)\}/g, (_, k) => sampleVars[k] ?? "")
    .replace(/[「（(]\s*[」）)]/g, "")
    .trim();
}

function renderQuickPhrasesEditor() {
  const d = state.replyLogic;
  d.quick_phrases = d.quick_phrases || [];
  const useEl = document.getElementById("rlUseQuickPhrases");
  const stratEl = document.getElementById("rlQuickStrategy");
  if (useEl) useEl.checked = d.reply_global.use_quick_phrases !== false;
  if (stratEl) stratEl.value = d.reply_global.quick_phrase_strategy || "first";

  const container = document.getElementById("quickPhrasesContainer");
  if (!container) return;
  const actions = d.available_actions || [];
  const extraIntents = [
    { name: "yinxing_composite", label: "yinxing_composite - 多步综合操作完成" },
    { name: "default", label: "default - 通用兜底（所有未单独配置动作）" },
  ];

  if (!d.quick_phrases.length) {
    container.innerHTML = `<div class="empty-state">暂无常用回复话语，点击右上角「+ 新增话语分组」或「一键极简口语风」快速生成</div>`;
    return;
  }

  container.innerHTML = d.quick_phrases
    .map((grp, i) => {
      const optsHtml = [
        ...actions.map(
          (a) =>
            `<option value="${esc(a.name)}" ${a.name === grp.intent ? "selected" : ""}>${esc(a.name)} - ${esc(
              (a.description || "").slice(0, 22)
            )}</option>`
        ),
        ...extraIntents.map(
          (a) => `<option value="${esc(a.name)}" ${a.name === grp.intent ? "selected" : ""}>${esc(a.label)}</option>`
        ),
      ].join("");
      const phrasesText = (grp.phrases || []).join("\n");
      const previewTxt = previewQuickPhraseSample(grp);
      return `
      <div class="qp-card${grp.enabled ? "" : " qp-disabled"}" data-qp-idx="${i}">
        <div class="item-card-head">
          <div class="item-card-head-left">
            <label class="switch">
              <input type="checkbox" class="qp-enabled" ${grp.enabled ? "checked" : ""} />
              <span class="slider"></span>
            </label>
            <input type="text" class="qp-label-input" value="${esc(grp.label || "")}" placeholder="分组名称如：补网费完成" />
          </div>
          <button type="button" class="btn btn-secondary btn-xs qp-del">删除</button>
        </div>
        <div class="field-row-2 mt-8">
          <label class="field">
            <span>对应操作动作</span>
            <select class="qp-intent">${optsHtml}</select>
          </label>
          <label class="field">
            <span>细分条件（仅网费区分正负）</span>
            <select class="qp-cond">
              <option value="any" ${grp.condition === "any" ? "selected" : ""}>不限（通用）</option>
              <option value="positive" ${grp.condition === "positive" ? "selected" : ""}>补网费（正数 +）</option>
              <option value="negative" ${grp.condition === "negative" ? "selected" : ""}>扣网费（负数 -）</option>
            </select>
          </label>
        </div>
        <label class="field mt-8">
          <span>常用回复话语（每行一条；直接写「好了」「补好了」即可，也支持变量）</span>
          <textarea class="qp-phrases" rows="3" placeholder="每行一条常用语，例如：\n好了\n补好了">${esc(phrasesText)}</textarea>
          <div class="var-bar">
            <span class="muted small">可选插变量：</span>
            ${["{uid}", "{money}", "{coupon_name}", "{coupon_keyword}", "{target_level}", "{store_name}"]
              .map((v) => `<button type="button" class="btn btn-chip btn-xs qp-insert-var" data-var="${v}">${v}</button>`)
              .join("")}
          </div>
        </label>
        <div class="qp-preview-line">
          <span class="pill pill-green" style="font-size:11px;padding:2px 7px;">实际发送预览</span>
          <span class="qp-preview-txt">${esc(previewTxt)}</span>
        </div>
      </div>`;
    })
    .join("");

  container.querySelectorAll(".qp-card").forEach((card) => {
    const idx = Number(card.dataset.qpIdx);
    const grp = state.replyLogic.quick_phrases[idx];
    const ta = card.querySelector(".qp-phrases");
    const prevEl = card.querySelector(".qp-preview-txt");
    const refreshPrev = () => {
      if (prevEl) prevEl.textContent = previewQuickPhraseSample(grp);
    };
    card.querySelector(".qp-enabled").addEventListener("change", (e) => {
      grp.enabled = e.target.checked;
      card.classList.toggle("qp-disabled", !grp.enabled);
    });
    card.querySelector(".qp-label-input").addEventListener("input", (e) => (grp.label = e.target.value));
    card.querySelector(".qp-intent").addEventListener("change", (e) => (grp.intent = e.target.value));
    card.querySelector(".qp-cond").addEventListener("change", (e) => {
      grp.condition = e.target.value;
      refreshPrev();
    });
    ta.addEventListener("input", (e) => {
      grp.phrases = e.target.value
        .split(/\r?\n/)
        .map((x) => x.trim())
        .filter(Boolean);
      refreshPrev();
    });
    card.querySelector(".qp-del").addEventListener("click", () => {
      state.replyLogic.quick_phrases.splice(idx, 1);
      renderQuickPhrasesEditor();
    });
    card.querySelectorAll(".qp-insert-var").forEach((btn) => {
      btn.addEventListener("click", () => {
        const start = ta.selectionStart ?? ta.value.length;
        const end = ta.selectionEnd ?? ta.value.length;
        ta.value = ta.value.slice(0, start) + btn.dataset.var + ta.value.slice(end);
        grp.phrases = ta.value
          .split(/\r?\n/)
          .map((x) => x.trim())
          .filter(Boolean);
        refreshPrev();
        ta.focus();
      });
    });
  });
}

function renderColleagueDutyEditor() {
  const d = state.replyLogic;
  d.colleague_duty = d.colleague_duty || {
    enabled: true,
    company_name: "重庆玩吧",
    colleague_names: [],
    done_reply_patterns: [],
    auto_discover_from_member_pane: true,
    suppress_window_seconds: 120,
    auto_resolve_human_queue: true,
  };
  const cd = d.colleague_duty;
  const setChk = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.checked = !!v;
  };
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.value = v ?? "";
  };
  setChk("cdEnabled", cd.enabled);
  setVal("cdCompanyName", cd.company_name || "重庆玩吧");
  setChk("cdAutoDiscover", cd.auto_discover_from_member_pane !== false);
  setChk("cdAutoResolveHq", cd.auto_resolve_human_queue !== false);
  setVal("cdSuppressSec", cd.suppress_window_seconds || 120);

  renderTagList("cdColleagueTags", cd.colleague_names || [], false, (idx) => {
    cd.colleague_names.splice(idx, 1);
    renderColleagueDutyEditor();
  });
  renderTagList("cdDoneTags", cd.done_reply_patterns || [], false, (idx) => {
    cd.done_reply_patterns.splice(idx, 1);
    renderColleagueDutyEditor();
  });

  const discEl = document.getElementById("cdDiscoveredTags");
  if (discEl) {
    const disc = d.discovered_colleagues || [];
    if (!disc.length) {
      discEl.innerHTML = `<span class="small muted">打开任意企微群并展开右侧「群成员」面板后将自动发现归属「${esc(cd.company_name || "重庆玩吧")}」的同事</span>`;
    } else {
      discEl.innerHTML = disc
        .map((n) => `<span class="tag" style="background:#ecfdf5;border-color:#a7f3d0;color:#065f46;">✓ ${esc(n)}</span>`)
        .join("");
    }
  }
}

async function loadReplyLogic() {
  state.replyLogic = await api("/api/reply-logic");
  renderReplyLogic();
}

function renderReplyLogic() {
  const d = state.replyLogic;
  renderQuickPhrasesEditor();
  renderColleagueDutyEditor();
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
  d.reply_global.use_quick_phrases = !!document.getElementById("rlUseQuickPhrases")?.checked;
  d.reply_global.quick_phrase_strategy = document.getElementById("rlQuickStrategy")?.value || "first";
  d.templates.missing_fields = document.getElementById("tplMissingFields").value;
  d.templates.action_failed = document.getElementById("tplActionFailed").value;
  d.templates.default_reply = document.getElementById("tplDefaultReply").value;

  if (d.colleague_duty) {
    d.colleague_duty.enabled = !!document.getElementById("cdEnabled")?.checked;
    d.colleague_duty.company_name = (document.getElementById("cdCompanyName")?.value || "重庆玩吧").trim();
    d.colleague_duty.auto_discover_from_member_pane = !!document.getElementById("cdAutoDiscover")?.checked;
    d.colleague_duty.auto_resolve_human_queue = !!document.getElementById("cdAutoResolveHq")?.checked;
    d.colleague_duty.suppress_window_seconds = Math.max(15, Number(document.getElementById("cdSuppressSec")?.value || 120));
  }

  await api("/api/reply-logic", {
    method: "PUT",
    body: JSON.stringify({
      reply_global: d.reply_global,
      rules: d.rules,
      quick_phrases: d.quick_phrases || [],
      colleague_duty: d.colleague_duty || null,
      templates: d.templates,
      group_policy: d.group_policy,
      min_confidence: d.min_confidence,
      mask_pii: d.mask_pii,
      sensitive_keywords: d.sensitive_keywords,
    }),
  });
  showToast("常用回复话语、同事值班协同与回复逻辑已保存并生效");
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
  const engEl = document.getElementById("waExecutionEngine");
  if (engEl) engEl.value = d.web_actions.execution_engine === "api_first" ? "api_first" : "browser_only";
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
      } else if (st.type === "select_yinxing_deduct_coupons") {
        paramFields = `
          <div class="field-row-2">
            <label class="field">
              <span>抵扣券筛选关键词（支持 {{deduct_keyword}}，留空则弹窗全选待核对）</span>
              <input type="text" class="st-value" value="${esc(st.value || "{{deduct_keyword}}")}" placeholder="{{deduct_keyword}}" />
            </label>
            <label class="field">
              <span>弹窗等待超时（毫秒）</span>
              <input type="number" class="st-timeout" value="${st.timeout_ms || 12000}" />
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
  const engEl = document.getElementById("waExecutionEngine");
  if (engEl) d.web_actions.execution_engine = engEl.value === "api_first" ? "api_first" : "browser_only";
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
  const [aliases, catalog, syncStatus, syncedGroups] = await Promise.all([
    api("/api/store-aliases"),
    api("/api/store-catalog"),
    api("/api/store-catalog/sync-status").catch(() => null),
    api("/api/store-catalog/synced-groups").catch(() => null),
  ]);
  state.storeAliases = aliases;
  state.storeCatalog = catalog;
  state.catalogSyncStatus = syncStatus;
  state.syncedGroupsData = syncedGroups;
  if (state.selectedChainIdx >= (catalog.chains || []).length) {
    state.selectedChainIdx = Math.max(0, (catalog.chains || []).length - 1);
  }
  renderAutoSyncStatus();
  renderSyncedGroupsPanel();
  renderStoreCatalog();
  renderStoreAliases();
}

function renderSyncedGroupsPanel() {
  const data = state.syncedGroupsData;
  const toggleBtn = document.getElementById("btnToggleSyncedGroups");
  const panel = document.getElementById("syncedGroupsPanel");
  const pillsEl = document.getElementById("syncedGroupsSummaryPills");
  const tbody = document.getElementById("syncedGroupsBody");
  if (toggleBtn && data) {
    const isOpen = panel && !panel.classList.contains("hidden");
    toggleBtn.textContent = `${isOpen ? "▴ 收起已同步的群" : "📋 查看已同步的群"} (${data.exact_whitelist_count || 0} 白名单群 / ${data.total_chains || 0} 连锁)`;
  }
  if (!panel || !tbody || !data) return;

  if (pillsEl) {
    pillsEl.innerHTML = `
      <span class="pill pill-blue">精确白名单群: ${data.exact_whitelist_count || 0}</span>
      <span class="pill pill-green">已绑实景表: ${data.bound_exact_count || 0}</span>
      <span class="pill ${data.unbound_exact_count ? "pill-amber" : "pill-gray"}">待建实景表: ${data.unbound_exact_count || 0}</span>
      <span class="pill pill-gray">正则监控规则: ${data.regex_whitelist_count || 0} 条 · 总实景连锁 ${data.total_chains || 0}</span>
    `;
  }

  const filterMode = document.getElementById("syncedGroupsFilter")?.value || "all";
  const kw = (document.getElementById("syncedGroupsSearch")?.value || "").trim().toLowerCase();
  const items = (data.items || []).filter((it) => {
    if (filterMode === "exact" && it.source !== "exact_whitelist") return false;
    if (filterMode === "bound" && !it.has_catalog_chain) return false;
    if (filterMode === "unbound" && it.has_catalog_chain) return false;
    if (filterMode === "regex" && it.source === "exact_whitelist") return false;
    if (kw) {
      const hay = `${it.session_name} ${it.chain_name} ${it.brand} ${it.city}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty-state">当前筛选条件下暂无已同步群聊</td></tr>`;
    return;
  }

  tbody.innerHTML = items
    .map((it) => {
      const srcPill =
        it.source === "exact_whitelist"
          ? `<span class="pill pill-green">精确白名单</span>`
          : it.source === "regex_chain"
          ? `<span class="pill pill-blue">正则覆盖</span>`
          : `<span class="pill pill-gray">仅实景表</span>`;
      const chainCell = it.has_catalog_chain
        ? `<div><strong>${esc(it.chain_name)}</strong></div><div class="muted small">${it.store_count} 店 · <span style="color:#15803d;">${it.online_count} 在线</span>${it.offline_count ? ` / ${it.offline_count} 离线` : ""}</div>`
        : `<span class="pill pill-amber">暂未绑定实景表（首条消息自动建链或点右侧补齐）</span>`;
      const actionBtn = it.has_catalog_chain
        ? `<button type="button" class="btn btn-secondary btn-xs btn-jump-chain" data-chain-id="${esc(it.chain_id)}">定位连锁</button>`
        : `<button type="button" class="btn btn-primary btn-xs btn-bind-group" data-group-name="${esc(it.session_name)}">⚡ 补建实景表</button>`;
      return `
        <tr>
          <td><strong>${esc(it.session_name)}</strong></td>
          <td>${srcPill}</td>
          <td>${chainCell}</td>
          <td>${actionBtn}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".btn-jump-chain").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cid = btn.dataset.chainId;
      const idx = (state.storeCatalog?.chains || []).findIndex((c) => c.id === cid);
      if (idx >= 0) {
        const body = document.getElementById("catalogSectionBody");
        const tog = document.getElementById("btnToggleCatalogSection");
        if (body && body.classList.contains("hidden")) {
          body.classList.remove("hidden");
          if (tog) tog.textContent = "▴ 收起清单管理";
        }
        state.selectedChainIdx = idx;
        renderChainSidebarList();
        renderChainEditor();
        document.getElementById("chainEditorPanel")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        showToast(`已定位到连锁：${state.storeCatalog.chains[idx].name}`);
      }
    });
  });

  tbody.querySelectorAll(".btn-bind-group").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const gName = btn.dataset.groupName;
      if (!gName) return;
      await runCatalogAutoSync({ extraGroups: [gName], addToWhitelist: true, refreshExisting: false });
    });
  });
}

function setManualScanUiActive(active) {
  document.getElementById("btnManualScanStart")?.classList.toggle("hidden", !!active);
  document.getElementById("btnManualScanStop")?.classList.toggle("hidden", !active);
  document.getElementById("manualScanLiveBar")?.classList.toggle("hidden", !active);
  const autoBtn = document.getElementById("btnScanWecomGroups");
  if (autoBtn) autoBtn.disabled = !!active;
}

function renderManualScanLiveStats(st) {
  const pills = document.getElementById("manualScanStatsPills");
  const ticker = document.getElementById("manualScanTicker");
  if (pills) {
    pills.innerHTML = `
      <span class="pill pill-blue">已录制 ${Number(st.elapsed_seconds || 0).toFixed(0)}s</span>
      <span class="pill pill-gray">已抓 ${st.frames_captured || 0} 帧</span>
      <span class="pill pill-green">累计识别 ${st.count || 0} 群</span>
      <span class="pill ${st.new_count ? "pill-amber" : "pill-green"}">未纳管 ${st.new_count || 0} 群</span>
    `;
  }
  if (ticker) {
    if (st.last_error) {
      ticker.innerHTML = `<span style="color:#dc2626;">提示：${esc(st.last_error)}</span>`;
    } else if ((st.recent_added || []).length) {
      ticker.innerHTML = `最新捕获：${st.recent_added.slice(-4).map((x) => `<span class="pill pill-gray" style="margin-right:4px;">${esc(x)}</span>`).join("")}`;
    } else {
      ticker.textContent = "等待你在企微消息列表滑动以捕获更多群...";
    }
  }
}

async function startManualWecomScan() {
  const saveRoiDefault = !!document.getElementById("wecomSaveRoiDefault")?.checked;
  try {
    const res = await api("/api/store-catalog/manual-scan/start", {
      method: "POST",
      body: JSON.stringify({
        scroll_roi: state.wecomScanRoi || null,
        save_roi_as_default: saveRoiDefault,
        max_duration_seconds: 180,
      }),
    });
    if (!res.ok) {
      showToast(res.reason || "启动手动滑动录制失败", "err");
      return;
    }
    setManualScanUiActive(true);
    renderManualScanLiveStats({ ...res, elapsed_seconds: 0 });
    showToast("开始手动录制！请切到企微自由上下滑动消息列表，滑完后点「停止录制」");

    clearInterval(state.manualScanPollTimer);
    state.manualScanPollTimer = setInterval(async () => {
      try {
        const st = await api("/api/store-catalog/manual-scan/status");
        renderManualScanLiveStats(st);
        if (!st.active) {
          clearInterval(state.manualScanPollTimer);
          state.manualScanPollTimer = null;
          await stopManualWecomScan();
        }
      } catch {}
    }, 800);
  } catch (err) {
    showToast(err.message, "err");
  }
}

async function stopManualWecomScan() {
  clearInterval(state.manualScanPollTimer);
  state.manualScanPollTimer = null;
  setManualScanUiActive(false);
  try {
    const res = await api("/api/store-catalog/manual-scan/stop", { method: "POST" });
    if (!res.ok) {
      showToast(res.reason || "停止录制失败", "err");
      return;
    }
    const box = document.getElementById("wecomScanResultBox");
    if (box) box.classList.remove("hidden");
    state.lastWecomScanResult = res;
    state.wecomScanSelectedSet = new Set(
      (res.groups || [])
        .filter((g) => !g.in_whitelist || !g.has_catalog_chain)
        .map((g) => g.session_name)
    );
    renderWecomScanResults();
    showToast(`手动滑动录制完成！共抓 ${res.pages_scanned || 1} 帧，识别 ${res.count || 0} 个群（未完整纳管 ${res.new_count || 0} 个）`);
  } catch (err) {
    showToast(err.message, "err");
  }
}

function renderAutoSyncStatus() {
  const bar = document.getElementById("autoSyncStatusBar");
  const st = state.catalogSyncStatus;
  const cat = state.storeCatalog;
  if (cat) {
    const enEl = document.getElementById("catAutoSyncEnabled");
    const hrEl = document.getElementById("catAutoSyncHours");
    const abEl = document.getElementById("catAutoBindNew");
    if (enEl) enEl.checked = cat.auto_sync_enabled !== false;
    if (abEl) abEl.checked = cat.auto_bind_new_groups !== false;
    if (hrEl) {
      const hrs = String(Math.round(Number(cat.auto_sync_interval_hours || 6)));
      if ([...hrEl.options].some((o) => o.value === hrs)) hrEl.value = hrs;
    }
  }
  if (!bar) return;
  if (!st) {
    bar.innerHTML = `<span class="pill pill-gray">同步状态暂不可用</span>`;
    return;
  }
  const lastAt = st.last_sync?.last_sync_at
    ? new Date(st.last_sync.last_sync_at).toLocaleString("zh-CN", { hour12: false })
    : "尚未执行过全自动同步";
  const cacheLabel = st.cache_total > 0 ? `银杏本地全量缓存: ${st.cache_total} 店` : "银杏全量缓存: 未拉取（点右侧一键同步生成）";
  const cookieLabel = st.has_cached_cookies ? "高速 Cookie 已就绪（免启浏览器）" : "首次同步自动保存登录 Cookie";
  bar.innerHTML = `
    <span class="pill pill-blue">实景清单: ${st.chain_count || 0} 连锁 / ${st.store_count || 0} 门店</span>
    <span class="pill pill-green">在线: ${st.online_store_count || 0}</span>
    <span class="pill pill-gray">离线: ${st.offline_store_count || 0}${st.unknown_store_count ? ` · 未知: ${st.unknown_store_count}` : ""}</span>
    <span class="pill ${st.cache_total > 0 ? "pill-green" : "pill-amber"}">${esc(cacheLabel)}</span>
    <span class="pill ${st.has_cached_cookies ? "pill-green" : "pill-amber"}">${esc(cookieLabel)}</span>
    <span class="pill pill-gray">上次全量同步: ${esc(lastAt)}</span>
  `;
}

async function runCatalogAutoSync({ extraGroups = [], addToWhitelist = false, refreshExisting = true } = {}) {
  const btnAll = document.getElementById("btnAutoSyncAll");
  const btnPaste = document.getElementById("btnAutoSyncPasteGroups");
  const resBox = document.getElementById("autoSyncResultBox");
  if (btnAll) btnAll.disabled = true;
  if (btnPaste) btnPaste.disabled = true;
  if (resBox) {
    resBox.classList.remove("hidden");
    resBox.innerHTML = `<div class="muted small">⏳ 正在自动连接银杏拉取全量门店、匹配新群并批量探测全部门店在线状态，请稍候（约 2~8 秒）...</div>`;
  }
  try {
    const res = await api("/api/store-catalog/auto-sync", {
      method: "POST",
      body: JSON.stringify({
        extra_groups: extraGroups,
        add_to_whitelist: addToWhitelist,
        refresh_existing_chains: refreshExisting,
        probe_online: true,
        force_browser_refresh: false,
      }),
    });
    if (!res.ok) {
      if (resBox) resBox.innerHTML = `<div class="pill pill-red">${esc(res.reason || "自动同步失败")}</div>`;
      showToast(res.reason || "自动同步失败", "err");
      return;
    }
    const addedChainsHtml = (res.added_chains || []).length
      ? `<div class="small" style="margin-top:6px;"><strong>新建连锁清单：</strong>${res.added_chains.map((c) => `${esc(c.name)}(${c.stores}店)`).join("、")}</div>`
      : "";
    const enrichedHtml = (res.enriched_chains || []).length
      ? `<div class="small" style="margin-top:4px;"><strong>存量连锁自动补齐新分店：</strong>${res.enriched_chains.map((c) => `${esc(c.name)}(+${c.added}店)`).join("、")}</div>`
      : "";
    const unmatchedHtml = (res.unmatched_groups || []).length
      ? `<div class="small muted" style="margin-top:4px;">未在银杏库匹配到连锁的群（单店或非标名，可手动绑定）：${res.unmatched_groups.map((g) => esc(g)).join("、")}</div>`
      : "";
    if (resBox) {
      resBox.innerHTML = `
        <div class="item-card" style="background:#f0fdf4;border-color:#86efac;">
          <div class="status-pill-row">
            <span class="pill pill-green">✅ 全自动同步完成（${esc(res.elapsed_seconds)}s）</span>
            <span class="pill pill-blue">银杏全量 ${res.master_store_count} 店</span>
            <span class="pill pill-blue">当前清单 ${res.chain_count} 连锁 / ${res.store_count} 店</span>
            <span class="pill pill-green">实时在线 ${res.online_store_count} · 离线 ${res.offline_store_count}</span>
            ${res.added_whitelist_count ? `<span class="pill pill-amber">新增白名单 +${res.added_whitelist_count} 群</span>` : ""}
            ${res.added_chain_count ? `<span class="pill pill-green">新建连锁 +${res.added_chain_count}</span>` : ""}
            ${res.added_store_count ? `<span class="pill pill-green">新增门店 +${res.added_store_count}</span>` : ""}
          </div>
          ${addedChainsHtml}${enrichedHtml}${unmatchedHtml}
        </div>
      `;
    }
    showToast(`全自动同步完成！${res.chain_count} 连锁 / ${res.store_count} 门店（在线 ${res.online_store_count}）`);
    await loadStoreAliases();
  } catch (err) {
    if (resBox) resBox.innerHTML = `<div class="pill pill-red">${esc(err.message)}</div>`;
    showToast(err.message, "err");
  } finally {
    if (btnAll) btnAll.disabled = false;
    if (btnPaste) btnPaste.disabled = false;
  }
}

function updateWecomRoiOverlay() {
  const rectEl = document.getElementById("wecomRoiRect");
  const badge = document.getElementById("wecomRoiCoordBadge");
  const roi = state.wecomScanRoi || state.wecomDefaultRoi;
  if (!rectEl) return;
  if (!roi || roi.length !== 4) {
    rectEl.classList.add("hidden");
    if (badge) badge.textContent = "当前选区：自动适配列表框";
    return;
  }
  const [x1, y1, x2, y2] = roi;
  rectEl.classList.remove("hidden");
  rectEl.style.left = `${(x1 * 100).toFixed(2)}%`;
  rectEl.style.top = `${(y1 * 100).toFixed(2)}%`;
  rectEl.style.width = `${((x2 - x1) * 100).toFixed(2)}%`;
  rectEl.style.height = `${((y2 - y1) * 100).toFixed(2)}%`;
  if (badge) {
    const label = state.wecomScanRoi ? "自定义框选" : "自动适配";
    badge.textContent = `${label}：左 ${Math.round(x1 * 100)}% · 上 ${Math.round(y1 * 100)}% · 右 ${Math.round(x2 * 100)}% · 下 ${Math.round(y2 * 100)}%`;
  }
}

async function openWecomRoiPicker(forceRefresh = false) {
  const box = document.getElementById("wecomRoiPickerBox");
  const img = document.getElementById("wecomRoiImg");
  if (!box || !img) return;
  if (!forceRefresh && !box.classList.contains("hidden") && img.getAttribute("src")) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const badge = document.getElementById("wecomRoiCoordBadge");
  if (badge) badge.textContent = "正在后台抓取企微窗口画面...";
  try {
    const res = await api("/api/store-catalog/wecom-preview", { method: "POST" });
    if (!res.ok) {
      if (badge) badge.textContent = res.reason || "抓取失败";
      showToast(res.reason || "抓取企微画面失败", "err");
      return;
    }
    state.wecomDefaultRoi = res.default_roi;
    img.onload = () => updateWecomRoiOverlay();
    img.src = res.image_url;
    updateWecomRoiOverlay();
  } catch (err) {
    if (badge) badge.textContent = err.message;
    showToast(err.message, "err");
  }
}

function bindWecomRoiDragEvents() {
  const stage = document.getElementById("wecomRoiStage");
  const img = document.getElementById("wecomRoiImg");
  if (!stage || !img || stage.dataset.dragBound === "1") return;
  stage.dataset.dragBound = "1";
  let dragging = false;
  let startPt = null;

  const relPoint = (ev) => {
    const r = img.getBoundingClientRect();
    if (!r.width || !r.height) return { x: 0, y: 0 };
    const x = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
    const y = Math.max(0, Math.min(1, (ev.clientY - r.top) / r.height));
    return { x, y };
  };

  stage.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || !img.getAttribute("src")) return;
    dragging = true;
    startPt = relPoint(ev);
    stage.setPointerCapture?.(ev.pointerId);
    ev.preventDefault();
  });

  stage.addEventListener("pointermove", (ev) => {
    if (!dragging || !startPt) return;
    const cur = relPoint(ev);
    const x1 = Math.min(startPt.x, cur.x);
    const y1 = Math.min(startPt.y, cur.y);
    const x2 = Math.max(startPt.x, cur.x);
    const y2 = Math.max(startPt.y, cur.y);
    if (x2 - x1 >= 0.03 && y2 - y1 >= 0.05) {
      state.wecomScanRoi = [
        Number(x1.toFixed(4)),
        Number(y1.toFixed(4)),
        Number(x2.toFixed(4)),
        Number(y2.toFixed(4)),
      ];
      updateWecomRoiOverlay();
    }
  });

  const finishDrag = () => {
    if (!dragging) return;
    dragging = false;
    startPt = null;
    if (state.wecomScanRoi) {
      showToast("已选中企微消息列表滑动范围，点击「滑动扫描企微群列表」即可按此范围扫描");
    }
  };
  stage.addEventListener("pointerup", finishDrag);
  stage.addEventListener("pointercancel", finishDrag);
}

function renderWecomScanResults() {
  const box = document.getElementById("wecomScanResultBox");
  const res = state.lastWecomScanResult;
  if (!box) return;
  if (!res) {
    box.innerHTML = "";
    box.classList.add("hidden");
    return;
  }
  const groups = res.groups || [];
  if (!groups.length) {
    box.innerHTML = `<div class="muted small">当前滑动范围内未扫到有效群聊，请确认企微窗口已展开并重试。</div>`;
    return;
  }
  const onlyNew = !!state.wecomScanOnlyNew;
  const scanQuery = (state.wecomScanSearch || "").trim().toLowerCase();
  const selectedSet = state.wecomScanSelectedSet || new Set();
  const visibleGroups = groups.filter((g) => {
    if (onlyNew && g.in_whitelist && g.has_catalog_chain) return false;
    if (scanQuery) {
      const hay = `${g.session_name} ${g.chain_name || ""} ${g.preview_chain_name || ""}`.toLowerCase();
      if (!hay.includes(scanQuery)) return false;
    }
    return true;
  });
  const roiTxt =
    Array.isArray(res.roi_used) && res.roi_used.length === 4
      ? `区域 ${Math.round(res.roi_used[0] * 100)}%-${Math.round(res.roi_used[2] * 100)}% × ${Math.round(res.roi_used[1] * 100)}%-${Math.round(res.roi_used[3] * 100)}%`
      : "";

  const rows = visibleGroups.length
    ? visibleGroups
        .map((g) => {
          const checked = selectedSet.has(g.session_name);
          const wlPill = g.in_whitelist
            ? `<span class="pill pill-green">已在白名单</span>`
            : `<span class="pill pill-amber">未在白名单</span>`;
          const catPill = g.has_catalog_chain
            ? `<span class="pill pill-blue">已绑: ${esc(g.chain_name)}</span>`
            : g.preview_store_count > 0
            ? `<span class="pill pill-green">可自动建链 · 预计 ${g.preview_store_count} 店</span>`
            : `<span class="pill pill-gray">未建链（同步时实时查银杏）</span>`;
          return `
            <label class="check-inline" style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:6px;background:#fff;border:1px solid #e2e8f0;">
              <span style="display:flex;align-items:center;gap:8px;">
                <input type="checkbox" class="wecom-scan-chk" value="${esc(g.session_name)}" ${checked ? "checked" : ""} />
                <strong>${esc(g.session_name)}</strong>
              </span>
              <span class="status-pill-row">${wlPill}${catPill}</span>
            </label>
          `;
        })
        .join("")
    : `<div class="muted small" style="padding:8px;">${
        scanQuery
          ? `未找到包含「${esc(state.wecomScanSearch)}」的群聊`
          : `🎉 本次扫描到的 ${groups.length} 个群已全部在白名单且已绑定实景门店！取消勾选「仅看未纳管」可查看全部。`
      }</div>`;

  box.innerHTML = `
    <div class="item-card-head" style="flex-wrap:wrap;gap:8px;">
      <div class="status-pill-row">
        <span class="pill pill-blue">${res.manual_mode ? `手动录制 ${res.pages_scanned || 1} 帧` : `共扫 ${res.pages_scanned || 1} 屏`} · 发现 ${groups.length} 群</span>
        <span class="pill ${res.new_count ? "pill-amber" : "pill-green"}">未完整纳管 ${res.new_count || 0} 群</span>
        ${res.reached_bottom ? `<span class="pill pill-green">已触底自动停止</span>` : ""}
        ${roiTxt ? `<span class="pill pill-gray">${esc(roiTxt)}</span>` : ""}
      </div>
      <div class="item-card-actions" style="flex-wrap:wrap;gap:6px;">
        <input
          type="search"
          id="wecomScanSearchInput"
          value="${esc(state.wecomScanSearch || "")}"
          placeholder="🔍 筛选扫出的群..."
          style="width:155px;padding:4px 8px;font-size:12px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;"
        />
        <label class="check-inline">
          <input type="checkbox" id="chkWecomScanOnlyNew" ${onlyNew ? "checked" : ""} />
          <span class="small">仅看未纳管</span>
        </label>
        <button type="button" class="btn btn-secondary btn-xs" id="btnWecomSelectAll">全选 (${visibleGroups.length})</button>
        <button type="button" class="btn btn-secondary btn-xs" id="btnWecomSelectNew">全选未纳管</button>
        <button type="button" class="btn btn-secondary btn-xs" id="btnWecomUnselectAll">取消勾选</button>
        <button type="button" class="btn btn-secondary btn-xs" id="btnWecomClearResults">清空列表</button>
        <button type="button" class="btn btn-primary btn-xs" id="btnOnboardScannedGroups">⚡ 一键纳管勾选的群 (${selectedSet.size})</button>
      </div>
    </div>
    <div class="stack-8" style="display:flex;flex-direction:column;gap:6px;max-height:320px;overflow:auto;margin-top:8px;">${rows}</div>
  `;

  const searchInp = box.querySelector("#wecomScanSearchInput");
  searchInp?.addEventListener("input", (e) => {
    const pos = e.target.selectionStart || e.target.value.length;
    state.wecomScanSearch = e.target.value;
    renderWecomScanResults();
    const nextInp = document.getElementById("wecomScanSearchInput");
    if (nextInp) {
      nextInp.focus();
      try {
        nextInp.setSelectionRange(pos, pos);
      } catch {}
    }
  });
  box.querySelector("#chkWecomScanOnlyNew")?.addEventListener("change", (e) => {
    state.wecomScanOnlyNew = e.target.checked;
    renderWecomScanResults();
  });
  box.querySelector("#btnWecomSelectAll")?.addEventListener("click", () => {
    visibleGroups.forEach((g) => selectedSet.add(g.session_name));
    state.wecomScanSelectedSet = selectedSet;
    renderWecomScanResults();
  });
  box.querySelector("#btnWecomSelectNew")?.addEventListener("click", () => {
    state.wecomScanSelectedSet = new Set(
      groups.filter((g) => !g.in_whitelist || !g.has_catalog_chain).map((g) => g.session_name)
    );
    renderWecomScanResults();
  });
  box.querySelector("#btnWecomUnselectAll")?.addEventListener("click", () => {
    state.wecomScanSelectedSet = new Set();
    renderWecomScanResults();
  });
  box.querySelector("#btnWecomClearResults")?.addEventListener("click", () => {
    state.lastWecomScanResult = null;
    state.wecomScanSelectedSet = new Set();
    state.wecomScanSearch = "";
    renderWecomScanResults();
    showToast("已清空企微扫描结果列表");
  });
  box.querySelectorAll(".wecom-scan-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const name = e.target.value;
      if (e.target.checked) selectedSet.add(name);
      else selectedSet.delete(name);
      const btnOnboard = box.querySelector("#btnOnboardScannedGroups");
      if (btnOnboard) btnOnboard.textContent = `⚡ 一键纳管勾选的群 (${selectedSet.size})`;
    });
  });
  box.querySelector("#btnOnboardScannedGroups")?.addEventListener("click", async () => {
    const selected = [...selectedSet];
    if (!selected.length) {
      showToast("请先勾选至少一个群", "err");
      return;
    }
    await runCatalogAutoSync({ extraGroups: selected, addToWhitelist: true, refreshExisting: false });
  });
}

async function scanWecomVisibleGroups() {
  const btn = document.getElementById("btnScanWecomGroups");
  const box = document.getElementById("wecomScanResultBox");
  const scrollPages = Number(document.getElementById("wecomScanScrollPages")?.value ?? 6);
  const returnToStart = !!document.getElementById("wecomScanReturnTop")?.checked;
  const saveRoiDefault = !!document.getElementById("wecomSaveRoiDefault")?.checked;

  if (btn) btn.disabled = true;
  if (box) {
    box.classList.remove("hidden");
    const tip =
      scrollPages > 0
        ? `🔍 正在后台无打扰滑动企微消息列表（最多向下 ${scrollPages} 屏，触底自动停，不抢焦点不点红点）...`
        : "🔍 正在后台无打扰扫描企业微信当前可见会话列表（PrintWindow 免点击）...";
    box.innerHTML = `<div class="muted small">${tip}</div>`;
  }
  try {
    const res = await api("/api/store-catalog/scan-wecom-groups", {
      method: "POST",
      body: JSON.stringify({
        scroll_pages: scrollPages,
        scroll_roi: state.wecomScanRoi || null,
        notches_per_page: 10,
        return_to_start: returnToStart,
        save_roi_as_default: saveRoiDefault,
      }),
    });
    if (!res.ok) {
      if (box) box.innerHTML = `<div class="small" style="color:#dc2626;">${esc(res.reason || "扫描失败")}</div>`;
      return;
    }
    state.lastWecomScanResult = res;
    state.wecomScanSelectedSet = new Set(
      (res.groups || [])
        .filter((g) => !g.in_whitelist || !g.has_catalog_chain)
        .map((g) => g.session_name)
    );
    renderWecomScanResults();
    showToast(`扫描完成！共扫 ${res.pages_scanned || 1} 屏，发现 ${res.count || 0} 个群（未完整纳管 ${res.new_count || 0} 个）`);
  } catch (err) {
    if (box) box.innerHTML = `<div class="small" style="color:#dc2626;">${esc(err.message)}</div>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderChainSidebarList() {
  const cat = state.storeCatalog;
  if (!cat) return;
  const listEl = document.getElementById("chainList");
  const footerEl = document.getElementById("chainListFooter");
  const badgeEl = document.getElementById("chainCountBadge");
  const chains = cat.chains || [];
  const q = (state.chainSearchQuery || "").trim().toLowerCase();

  const indexed = chains.map((c, idx) => ({ chain: c, idx }));
  const filtered = q
    ? indexed.filter(({ chain }) => {
        const basic = `${chain.name || ""} ${chain.id || ""} ${chain.brand || ""} ${chain.city || ""} ${(chain.group_patterns || []).join(" ")}`.toLowerCase();
        if (basic.includes(q)) return true;
        return (chain.stores || []).some((s) =>
          `${s.name || ""} ${s.mch_id || ""} ${s.server_id || ""} ${s.city || ""} ${(s.aliases || []).join(" ")}`
            .toLowerCase()
            .includes(q)
        );
      })
    : indexed;

  if (badgeEl) {
    badgeEl.textContent = q ? `命中 ${filtered.length}/${chains.length}` : `${chains.length} 条`;
  }

  if (!filtered.length) {
    listEl.innerHTML = `<div class="muted small" style="padding:10px 4px;">${
      q ? `未搜到与「${esc(state.chainSearchQuery)}」匹配的连锁或门店` : '暂无连锁清单，点“+ 新建”'
    }</div>`;
    if (footerEl) footerEl.innerHTML = "";
    return;
  }

  const COLLAPSED_LIMIT = 8;
  const expanded = !!state.chainListExpanded || !!q;
  let visible = expanded ? filtered : filtered.slice(0, COLLAPSED_LIMIT);
  // Always keep currently selected chain visible even when collapsed
  if (!expanded && !visible.some((x) => x.idx === state.selectedChainIdx)) {
    const sel = filtered.find((x) => x.idx === state.selectedChainIdx);
    if (sel) visible = [sel, ...visible.slice(0, COLLAPSED_LIMIT - 1)];
  }

  listEl.innerHTML = visible
    .map(({ chain: c, idx }) => {
      const enabledCnt = (c.stores || []).filter((s) => s.enabled).length;
      const onlineCnt = (c.stores || []).filter((s) => s.is_online === true).length;
      return `
        <div class="flow-list-item ${idx === state.selectedChainIdx ? "active" : ""}" data-chain-idx="${idx}">
          <strong>${esc(c.name || c.id)}</strong>
          <div class="muted small">群匹配: ${esc((c.group_patterns || []).join(", ") || "未绑定")} · ${enabledCnt}/${(c.stores || []).length} 店${
        onlineCnt ? ` · ${onlineCnt} 在线` : ""
      }</div>
        </div>`;
    })
    .join("");

  listEl.querySelectorAll(".flow-list-item").forEach((el) => {
    el.addEventListener("click", () => {
      state.selectedChainIdx = Number(el.dataset.chainIdx);
      renderChainSidebarList();
      renderChainEditor();
    });
  });

  if (footerEl) {
    if (!q && filtered.length > COLLAPSED_LIMIT) {
      footerEl.innerHTML = `<button type="button" class="btn btn-secondary btn-xs" id="btnExpandChainList" style="width:100%;">${
        state.chainListExpanded
          ? `▴ 收起连锁列表（仅显示前 ${COLLAPSED_LIMIT} 条）`
          : `▾ 展开全部 ${filtered.length} 条连锁（已折叠其余 ${filtered.length - visible.length} 条）`
      }</button>`;
      footerEl.querySelector("#btnExpandChainList")?.addEventListener("click", () => {
        state.chainListExpanded = !state.chainListExpanded;
        renderChainSidebarList();
      });
    } else {
      footerEl.innerHTML = "";
    }
  }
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
  renderChainSidebarList();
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

      <div class="card-header compact" style="flex-wrap:wrap;gap:8px;">
        <h3>门店列表（${(chain.stores || []).length} 家，取消勾选可停用旧商户）</h3>
        <div class="item-card-actions">
          <input
            type="search"
            id="ceStoreSearchInput"
            placeholder="🔍 搜本连锁门店 / 商户ID / 俗称..."
            style="width:210px;padding:5px 8px;font-size:12px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;"
          />
          <button type="button" class="btn btn-secondary btn-sm" id="btnAddCatalogStore">+ 手动添加门店</button>
        </div>
      </div>
      <div class="table-wrap chain-store-table-wrap">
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

  panel.querySelector("#ceStoreSearchInput")?.addEventListener("input", (e) => {
    const kw = (e.target.value || "").trim().toLowerCase();
    panel.querySelectorAll("#ceStoresBody tr[data-st-idx]").forEach((tr) => {
      const idx = Number(tr.dataset.stIdx);
      const st = chain.stores[idx];
      if (!kw || !st) {
        tr.style.display = "";
        return;
      }
      const hay = `${st.server_id || ""} ${st.mch_id || ""} ${st.name || ""} ${st.city || ""} ${(st.aliases || []).join(" ")}`.toLowerCase();
      tr.style.display = hay.includes(kw) ? "" : "none";
    });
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
  const enEl = document.getElementById("catAutoSyncEnabled");
  const hrEl = document.getElementById("catAutoSyncHours");
  const abEl = document.getElementById("catAutoBindNew");
  if (enEl) cat.auto_sync_enabled = enEl.checked;
  if (hrEl) cat.auto_sync_interval_hours = Number(hrEl.value) || 6;
  if (abEl) cat.auto_bind_new_groups = abEl.checked;

  await Promise.all([
    api("/api/store-aliases", { method: "PUT", body: JSON.stringify(d) }),
    api("/api/store-catalog", { method: "PUT", body: JSON.stringify(cat) }),
  ]);
  showToast("连锁门店清单与自动同步配置已保存并生效");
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
  const ctxLen = Number(document.getElementById("localCtxLen")?.value || 6144);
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

        const hqIntentPickerHtml = renderIntentMultiPicker(intents, dec.intent || "");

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
          <div class="reprocess-box hq-reprocess-box">
            <div class="reprocess-box-head">
              <strong style="font-size:12.5px;color:#312e81;">✍️ 写出正确处理方式 / 修正指令（直接重新识别并执行到银杏，无需再手动处理一遍）</strong>
              <button type="button" class="btn btn-chip btn-xs hq-btn-preview">👁️ 预览重新识别</button>
            </div>
            <textarea class="hq-corrected-text" rows="2" placeholder="直接写出正确指令，如：26001386 扣1288网费 / 26001386 清空网费 / 26821989 核销2张50券补100">${esc(text)}</textarea>
            <div class="reprocess-preview-bar hq-preview-bar">
              <span class="small muted">修改上方指令或点选门店/意图后，点「预览重新识别」或直接点下方执行按钮</span>
            </div>
          </div>

          ${candBtnsHtml}
          <div class="field-row-2">
            <label class="field">
              <span>人工识别结论（决定自动生成哪种记忆）</span>
              <select class="hq-mode">
                <option value="bind_store" ${defaultMode === "bind_store" ? "selected" : ""}>识别并绑定门店（同人 + 同店关键词记忆）</option>
                <option value="bind_intent" ${defaultMode === "bind_intent" ? "selected" : ""}>识别业务意图（支持多选复合流记忆）</option>
                <option value="direct_reply">设为固定回复（相似问题回复记忆）</option>
                <option value="ignore_sender">忽略该发送人（同事/机器人记忆）</option>
                <option value="ignore_case">忽略此类消息（相似模板静默忽略）</option>
              </select>
            </label>
            <label class="field">
              <span>记忆生效范围</span>
              <select class="hq-scope">
                <option value="group" selected>仅当前群 / 所属连锁（推荐）</option>
                <option value="global">全局所有群生效</option>
              </select>
            </label>
          </div>

          <div class="hq-intent-wrap">${hqIntentPickerHtml}</div>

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

          <div class="item-card-head" style="flex-wrap:wrap;gap:8px;">
            <div class="item-card-head-left small">
              <label class="check-inline"><input type="checkbox" class="hq-rem-sender" checked /><span>记住此人门店</span></label>
              <label class="check-inline"><input type="checkbox" class="hq-rem-kw" checked /><span>记住分店关键词</span></label>
              <label class="check-inline"><input type="checkbox" class="hq-rem-case" checked /><span>记住相似消息模式</span></label>
            </div>
            <div class="item-card-actions" style="flex-wrap:wrap;gap:6px;">
              <button type="button" class="btn btn-secondary btn-xs resolve-learn" data-id="${item.id}">仅建记忆归档</button>
              <button type="button" class="btn btn-primary btn-xs hq-reprocess-brake" data-id="${item.id}">🔄 建记忆并重新识别填表（先刹车）</button>
              <button type="button" class="btn-confirm-exec btn-xs hq-reprocess-exec" data-id="${item.id}">🚀 建记忆并重新识别直接执行</button>
            </div>
          </div>
        </div>
      </div>`;
      })
      .join("");

    qEl.querySelectorAll(".human-queue-card").forEach((card) => {
      const modeSel = card.querySelector(".hq-mode");
      const storeFields = card.querySelector(".hq-store-fields");
      const replyField = card.querySelector(".hq-reply-field");
      const hqIntentWrap = card.querySelector(".hq-intent-wrap");
      const hqReprocessBox = card.querySelector(".hq-reprocess-box");
      const hqBrakeBtn = card.querySelector(".hq-reprocess-brake");
      const hqExecBtn = card.querySelector(".hq-reprocess-exec");
      const hqCorrectedEl = card.querySelector(".hq-corrected-text");
      const hqPreviewBar = card.querySelector(".hq-preview-bar");
      const hqIntentPicker = bindIntentMultiPicker(card);
      let hqIntentManuallyEdited = false;
      hqCorrectedEl?.addEventListener("input", () => {
        hqIntentManuallyEdited = false;
      });
      card.querySelectorAll(".intent-chip-btn, .intent-clear-btn").forEach((b) => {
        b.addEventListener("click", () => {
          hqIntentManuallyEdited = true;
        });
      });

      const buildHqReprocessPayload = (execMode) => {
        const kws = card
          .querySelector(".hq-kws")
          .value.split(/[,，、|]+/)
          .map((x) => x.trim())
          .filter(Boolean);
        return {
          resolution_mode: modeSel.value,
          scope: card.querySelector(".hq-scope").value,
          server_id: card.querySelector(".hq-srv").value.trim(),
          mch_id: card.querySelector(".hq-mch").value.trim(),
          store_name: card.querySelector(".hq-sname").value.trim(),
          intent: hqIntentPicker.getIntentStr(),
          intents: hqIntentPicker.getIntents(),
          reply_template: card.querySelector(".hq-reply").value.trim(),
          custom_keywords: kws,
          remember_sender_store: card.querySelector(".hq-rem-sender").checked,
          remember_keyword_store: card.querySelector(".hq-rem-kw").checked,
          remember_similar_case: card.querySelector(".hq-rem-case").checked,
          note: card.querySelector(".hq-note").value.trim(),
          corrected_text: (hqCorrectedEl?.value || "").trim(),
          execute_mode: execMode,
          save_memory: true,
          use_llm_fallback: execMode !== "preview",
          intent_manually_edited: hqIntentManuallyEdited,
        };
      };

      const renderHqPreview = (res) => {
        if (!hqPreviewBar) return;
        const storeTxt = res.store?.store_name
          ? `${res.store.store_name}${res.store.mch_id ? ` (${res.store.mch_id})` : ""}`
          : "未确定门店";
        const actsHtml = (res.actions || [])
          .map((a, i) => `<span class="pill pill-purple" style="font-size:11px;padding:2px 7px;">${i + 1}. ${esc(a.title || a.intent)} (${esc(JSON.stringify(a.fields || {}))})</span>`)
          .join(" ➔ ");
        if (res.ok) {
          hqPreviewBar.className = "reprocess-preview-bar hq-preview-bar is-ok";
          hqPreviewBar.innerHTML = `<div><strong>✅ 已识别可执行：</strong>门店【${esc(storeTxt)}】</div><div style="margin-top:4px;display:flex;gap:5px;flex-wrap:wrap;">${actsHtml}</div>${res.suggested_reply ? `<div class="small" style="margin-top:4px;color:#065f46;">💬 对应话术：<strong>「${esc(res.suggested_reply)}」</strong></div>` : ""}`;
        } else {
          hqPreviewBar.className = "reprocess-preview-bar hq-preview-bar is-warn";
          hqPreviewBar.innerHTML = `<div><strong>⚠️ ${esc(res.reason || "暂无法直接执行")}</strong></div>`;
        }
      };

      const syncModeVisibility = () => {
        const m = modeSel.value;
        const hideAction = m === "ignore_sender" || m === "ignore_case" || m === "direct_reply";
        storeFields.classList.toggle("hidden", hideAction);
        replyField.classList.toggle("hidden", m !== "direct_reply");
        if (hqIntentWrap) hqIntentWrap.classList.toggle("hidden", hideAction);
        if (hqReprocessBox) hqReprocessBox.classList.toggle("hidden", hideAction);
        if (hqBrakeBtn) hqBrakeBtn.classList.toggle("hidden", hideAction);
        if (hqExecBtn) hqExecBtn.classList.toggle("hidden", hideAction);
      };
      syncModeVisibility();
      modeSel.addEventListener("change", syncModeVisibility);

      card.querySelector(".hq-btn-preview")?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          const p = buildHqReprocessPayload("preview");
          p.use_llm_fallback = true;
          const res = await api(`/api/human-queue/${card.dataset.qid}/reprocess`, { method: "POST", body: JSON.stringify(p) });
          renderHqPreview(res);
        } catch (err) {
          showToast(err.message, "err");
        } finally {
          btn.disabled = false;
        }
      });

      const runHqReprocess = async (execMode, btnEl) => {
        const p = buildHqReprocessPayload(execMode);
        if (execMode === "execute") {
          const prev = await api(`/api/human-queue/${card.dataset.qid}/reprocess`, {
            method: "POST",
            body: JSON.stringify({ ...p, execute_mode: "preview", use_llm_fallback: true }),
          });
          renderHqPreview(prev);
          if (!prev.ok) {
            showToast(prev.reason || "修正指令尚未识别完整", "err");
            return;
          }
          if (!confirm(`⚠️ 确认保存长期记忆并立即在银杏真实执行？\n门店：${prev.store?.store_name || "-"}\n话术：「${prev.suggested_reply || "好了"}」`)) {
            return;
          }
        }
        const origTxt = btnEl.textContent;
        btnEl.disabled = true;
        btnEl.textContent = execMode === "brake" ? "⏳ 填表刹车中..." : "⏳ 真实执行中...";
        try {
          const res = await api(`/api/human-queue/${card.dataset.qid}/reprocess`, { method: "POST", body: JSON.stringify(p) });
          if (res.ok) {
            showToast(res.message || "重新识别并处理完成！", "ok");
            await loadLogs();
            loadOverview();
          } else {
            renderHqPreview(res);
            showToast(res.reason || "处理失败", "err");
            btnEl.disabled = false;
            btnEl.textContent = origTxt;
          }
        } catch (err) {
          showToast(err.message, "err");
          btnEl.disabled = false;
          btnEl.textContent = origTxt;
        }
      };
      hqBrakeBtn?.addEventListener("click", (e) => runHqReprocess("brake", e.currentTarget));
      hqExecBtn?.addEventListener("click", (e) => runHqReprocess("execute", e.currentTarget));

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
        const pickedIntents = hqIntentPicker.getIntents();
        const intent = hqIntentPicker.getIntentStr();
        const reply = card.querySelector(".hq-reply").value.trim();
        if (mode === "bind_store" && !mch) {
          showToast("请先点选上方候选门店或填写精确商户ID (mch_id)", "err");
          return;
        }
        if (mode === "bind_intent" && !pickedIntents.length) {
          showToast("请至少点选 1 个正确的业务动作意图（支持多选复合流）", "err");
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
          intents: pickedIntents,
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
      if (m.resolved_intent) resParts.push(`意图：${formatIntentDisplay(m.resolved_intent)}`);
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

  // Quick Reply Phrases & Colleague Duty controls
  document.getElementById("btnQpPresetShort")?.addEventListener("click", () => {
    state.replyLogic.quick_phrases = JSON.parse(JSON.stringify(QP_PRESET_SHORT));
    renderQuickPhrasesEditor();
    showToast("已填充极简口语常用话语，点右上角「保存当前配置」生效");
  });
  document.getElementById("btnQpPresetDetailed")?.addEventListener("click", () => {
    state.replyLogic.quick_phrases = JSON.parse(JSON.stringify(QP_PRESET_DETAILED));
    renderQuickPhrasesEditor();
    showToast("已填充带会员ID核对常用话语，点右上角「保存当前配置」生效");
  });
  document.getElementById("btnAddQuickPhrase")?.addEventListener("click", () => {
    const n = (state.replyLogic.quick_phrases || []).length + 1;
    state.replyLogic.quick_phrases.push({
      id: `qp_custom_${n}`,
      label: `自定义话语 ${n}`,
      intent: "default",
      condition: "any",
      enabled: true,
      phrases: ["好了"],
    });
    renderQuickPhrasesEditor();
  });
  const addCdColleague = () => {
    const inp = document.getElementById("inputCdColleague");
    const v = (inp?.value || "").trim();
    if (!v || !state.replyLogic?.colleague_duty) return;
    if (!state.replyLogic.colleague_duty.colleague_names.includes(v)) {
      state.replyLogic.colleague_duty.colleague_names.push(v);
      inp.value = "";
      renderColleagueDutyEditor();
    }
  };
  document.getElementById("btnAddCdColleague")?.addEventListener("click", addCdColleague);
  document.getElementById("inputCdColleague")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addCdColleague(); }
  });
  const addCdDoneWord = () => {
    const inp = document.getElementById("inputCdDoneWord");
    const v = (inp?.value || "").trim();
    if (!v || !state.replyLogic?.colleague_duty) return;
    if (!state.replyLogic.colleague_duty.done_reply_patterns.includes(v)) {
      state.replyLogic.colleague_duty.done_reply_patterns.push(v);
      inp.value = "";
      renderColleagueDutyEditor();
    }
  };
  document.getElementById("btnAddCdDoneWord")?.addEventListener("click", addCdDoneWord);
  document.getElementById("inputCdDoneWord")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); addCdDoneWord(); }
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
  document.getElementById("btnAutoSyncAll")?.addEventListener("click", () => {
    runCatalogAutoSync({ extraGroups: [], addToWhitelist: false, refreshExisting: true });
  });
  document.getElementById("btnToggleSyncedGroups")?.addEventListener("click", async () => {
    const panel = document.getElementById("syncedGroupsPanel");
    if (!panel) return;
    const willOpen = panel.classList.contains("hidden");
    panel.classList.toggle("hidden", !willOpen);
    if (willOpen) {
      try {
        state.syncedGroupsData = await api("/api/store-catalog/synced-groups");
      } catch {}
    }
    renderSyncedGroupsPanel();
  });
  document.getElementById("btnCloseSyncedGroups")?.addEventListener("click", () => {
    document.getElementById("syncedGroupsPanel")?.classList.add("hidden");
    renderSyncedGroupsPanel();
  });
  document.getElementById("btnRefreshSyncedGroups")?.addEventListener("click", async () => {
    state.syncedGroupsData = await api("/api/store-catalog/synced-groups");
    renderSyncedGroupsPanel();
    showToast("已刷新已同步群聊列表");
  });
  document.getElementById("syncedGroupsFilter")?.addEventListener("change", renderSyncedGroupsPanel);
  document.getElementById("syncedGroupsSearch")?.addEventListener("input", renderSyncedGroupsPanel);
  document.getElementById("btnManualScanStart")?.addEventListener("click", startManualWecomScan);
  document.getElementById("btnManualScanStop")?.addEventListener("click", stopManualWecomScan);
  document.getElementById("btnManualScanStopInline")?.addEventListener("click", stopManualWecomScan);
  document.getElementById("btnPickWecomScrollRoi")?.addEventListener("click", () => openWecomRoiPicker(false));
  document.getElementById("btnRefreshWecomPreview")?.addEventListener("click", () => openWecomRoiPicker(true));
  document.getElementById("btnResetWecomRoi")?.addEventListener("click", () => {
    state.wecomScanRoi = null;
    updateWecomRoiOverlay();
    showToast("已恢复自动适配的企微会话列表滑动范围");
  });
  document.getElementById("btnCloseWecomRoi")?.addEventListener("click", () => {
    document.getElementById("wecomRoiPickerBox")?.classList.add("hidden");
  });
  bindWecomRoiDragEvents();
  document.getElementById("btnScanWecomGroups")?.addEventListener("click", scanWecomVisibleGroups);
  document.getElementById("btnAutoSyncPasteGroups")?.addEventListener("click", async () => {
    const raw = document.getElementById("autoSyncExtraGroups")?.value || "";
    const groups = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (!groups.length) {
      showToast("请先粘贴至少一个企微群名（每行一个）", "err");
      return;
    }
    const addWl = !!document.getElementById("autoSyncAddWhitelist")?.checked;
    await runCatalogAutoSync({ extraGroups: groups, addToWhitelist: addWl, refreshExisting: false });
    const ta = document.getElementById("autoSyncExtraGroups");
    if (ta) ta.value = "";
  });
  document.getElementById("btnToggleCatalogSection")?.addEventListener("click", (e) => {
    const body = document.getElementById("catalogSectionBody");
    if (!body) return;
    const collapsed = body.classList.toggle("hidden");
    e.currentTarget.textContent = collapsed ? "▾ 展开清单管理" : "▴ 收起清单管理";
  });
  document.getElementById("chainSearchInput")?.addEventListener("input", (e) => {
    state.chainSearchQuery = e.target.value;
    renderChainSidebarList();
  });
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
  document.getElementById("btnJumpShadowFeed")?.addEventListener("click", () => switchTab("shadow"));

  // Shadow Live Feed 1-click runtime switches (Brake / Shadow / Live Yinxing / Quote Reply)
  const updateQuickRuntimeFlag = async (patch, successMsg) => {
    try {
      const res = await api("/api/control/runtime-flags", {
        method: "POST",
        body: JSON.stringify(patch),
      });
      showToast(successMsg);
      state.lastShadowSignature = "";
      await Promise.all([loadShadowFeed(false), loadOverview().catch(() => {})]);
      if (state.actionFlows && state.actionFlows.web_actions) {
        state.actionFlows.web_actions.dry_run_writes = !!res.dry_run_writes;
        state.actionFlows.web_actions.shadow_skip_web_browser = !!res.shadow_skip_web_browser;
        state.actionFlows.web_actions.execution_engine = res.execution_engine || "browser_only";
        const drEl = document.getElementById("waDryRunWrites");
        const skEl = document.getElementById("waShadowSkipBrowser");
        const egEl = document.getElementById("waExecutionEngine");
        if (drEl) drEl.checked = !!res.dry_run_writes;
        if (skEl) skEl.checked = !!res.shadow_skip_web_browser;
        if (egEl) egEl.value = res.execution_engine === "api_first" ? "api_first" : "browser_only";
      }
    } catch (err) {
      showToast(err.message, "err");
      loadShadowFeed(false).catch(() => {});
    }
  };
  const runYinxingApiHealthTest = async (btnEl) => {
    const orig = btnEl?.textContent || "";
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "⏳ 测试中...";
    }
    try {
      const res = await api("/api/web-actions/test-api", { method: "POST" });
      if (res.ok) showToast(res.message || "银杏 API 直连测试通过", "ok");
      else showToast(res.reason || "银杏 API 直连测试失败（请先登录银杏）", "err");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    }
  };
  document.getElementById("btnQuickTestApi")?.addEventListener("click", (e) => runYinxingApiHealthTest(e.currentTarget));
  document.getElementById("btnTestYinxingApi")?.addEventListener("click", (e) => runYinxingApiHealthTest(e.currentTarget));
  document.getElementById("chkQuickApiMode")?.addEventListener("change", (e) => {
    const apiOn = e.target.checked;
    updateQuickRuntimeFlag(
      { execution_engine: apiOn ? "api_first" : "browser_only" },
      apiOn
        ? "已切换为 ⚡ API 直连模式（~0.3秒，写前异常自动回落浏览器兜底）"
        : "已切换为 🌐 浏览器实机模式（Playwright 可视化填表）"
    );
  });
  document.getElementById("chkQuickBrake")?.addEventListener("change", (e) => {
    const on = e.target.checked;
    if (!on && !window.confirm("⚠️ 确认关闭「刹车模式」吗？\n关闭后，识别完整的银杏工单将不再停在提交前，而是直接向银杏后台提交并走三层校验！")) {
      e.target.checked = true;
      return;
    }
    updateQuickRuntimeFlag(
      { dry_run_writes: on },
      on ? "已开启刹车模式：银杏填完表将在提交前截图暂停等你确认" : "已关闭刹车模式：银杏将直接提交并执行三层结果强校验"
    );
  });
  document.getElementById("chkQuickShadow")?.addEventListener("change", (e) => {
    const on = e.target.checked;
    if (!on && !window.confirm("⚠️ 确认关闭「影子模式」切为正式发送吗？\n关闭后，校验通过的工单将直接向企业微信群发送回复！")) {
      e.target.checked = true;
      return;
    }
    updateQuickRuntimeFlag(
      { shadow_mode: on },
      on ? "已开启影子模式：绝不向企微发消息" : "已切为正式发送模式：银杏操作校验通过后将向企微回复"
    );
  });
  document.getElementById("chkQuickYinxingLive")?.addEventListener("change", (e) => {
    const live = e.target.checked;
    updateQuickRuntimeFlag(
      { shadow_skip_web_browser: !live },
      live ? "已开启银杏实机联动（按刹车模式控制是否最终提交）" : "已切为纯离线推演（不启动银杏浏览器）"
    );
  });
  document.getElementById("chkQuickQuoteReply")?.addEventListener("change", (e) => {
    const on = e.target.checked;
    updateQuickRuntimeFlag(
      { quote_original_message: on },
      on ? "已开启：正式发企微时将自动引用原消息再回复" : "已关闭：正式发企微时直接发送回复（不引用）"
    );
  });

  // Shadow Live Feed controls
  document.getElementById("btnShadowStart")?.addEventListener("click", async () => {
    await startListener("shadow");
    loadShadowFeed();
  });
  document.getElementById("btnShadowStop")?.addEventListener("click", async () => {
    await stopListener();
    loadShadowFeed();
  });
  document.getElementById("btnShadowRefreshNow")?.addEventListener("click", () => loadShadowFeed());
  document.getElementById("chkShadowAutoRefresh")?.addEventListener("change", syncShadowAutoRefresh);
  document.getElementById("chkShadowOnlyUnresolved")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("chkShadowExpandAll")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("chkShadowHideOffline")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("shadowLimitSelect")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("shadowIntentSelect")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("shadowTimeSelect")?.addEventListener("change", () => loadShadowFeed(false));
  document.getElementById("btnShadowResetFilters")?.addEventListener("click", () => {
    state.shadowSubfilter = "all";
    const sInp = document.getElementById("shadowSearchInput");
    const iSel = document.getElementById("shadowIntentSelect");
    const tSel = document.getElementById("shadowTimeSelect");
    if (sInp) sInp.value = "";
    if (iSel) iSel.value = "";
    if (tSel) tSel.value = "0";
    state.selectedShadowHashes.clear();
    loadShadowFeed(false);
  });
  document.querySelectorAll("#shadowQuickChips .sq-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.shadowSubfilter = chip.dataset.subfilter || "all";
      // Auto-switch to an appropriate top tile when picking specific subfilters
      if (state.shadowSubfilter === "dry_run_brake" || state.shadowSubfilter === "store_ambiguous" || state.shadowSubfilter === "llm_offline") {
        if (state.shadowFilter === "ignored" || state.shadowFilter === "shadow_ready") {
          state.shadowFilter = "need_human";
        }
      } else if (state.shadowSubfilter === "fast_rule" && state.shadowFilter === "ignored") {
        state.shadowFilter = "actionable";
      }
      state.selectedShadowHashes.clear();
      loadShadowFeed(false);
    });
  });
  document.getElementById("btnShadowClearScope")?.addEventListener("click", runShadowClearScope);
  document.getElementById("btnShadowSelectAll")?.addEventListener("click", () => {
    const traces = (state.shadowFeed && state.shadowFeed.traces) || [];
    traces.forEach((t) => {
      if (t.msg_hash) state.selectedShadowHashes.add(t.msg_hash);
    });
    document.querySelectorAll("#shadowFeedList .vt-select-chk").forEach((chk) => {
      chk.checked = true;
      chk.closest(".trace-card")?.classList.add("is-selected");
    });
    updateShadowBatchBar();
  });
  document.getElementById("btnShadowUnselectAll")?.addEventListener("click", () => {
    state.selectedShadowHashes.clear();
    document.querySelectorAll("#shadowFeedList .vt-select-chk").forEach((chk) => {
      chk.checked = false;
      chk.closest(".trace-card")?.classList.remove("is-selected");
    });
    updateShadowBatchBar();
  });
  document.querySelectorAll("#shadowBatchBar .shadow-batch-btn").forEach((btn) => {
    btn.addEventListener("click", () => runShadowBatchAction(btn.dataset.batchAction));
  });
  document.querySelectorAll("#shadowFilterGrid .sf-tile").forEach((tile) => {
    tile.addEventListener("click", () => {
      state.shadowFilter = tile.dataset.sfFilter || "actionable";
      state.selectedShadowHashes.clear();
      loadShadowFeed();
    });
  });
  let shadowSearchDebounce = null;
  document.getElementById("shadowSearchInput")?.addEventListener("input", () => {
    clearTimeout(shadowSearchDebounce);
    shadowSearchDebounce = setTimeout(() => loadShadowFeed(true), 250);
  });

  document.getElementById("btnCaptureRoiPreview")?.addEventListener("click", captureRoiLivePreview);
  document.getElementById("btnOpenYinxingLogin")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/web-actions/open-login", { method: "POST" });
      if (res.ok) showToast(res.message || "已弹出银杏登录浏览器", "ok");
      else showToast(res.reason || "打开银杏登录浏览器失败", "err");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // Initial load
  loadOverview();
  syncShadowAutoRefresh();
});
