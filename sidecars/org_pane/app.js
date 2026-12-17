(async () => {
  const ACTIVE_POLL_MS = 2500;
  const IDLE_POLL_MS = 4000;
  const MAX_BACKOFF_MS = 30000;
  const STREAM_RETRY_MS = 1000;
  const LEADER_TIMEOUT_MS = 10_000;
  const UNREAD_FRESH_MS = 60 * 60 * 1000;
  const PREF_KEY = 'agent-kit-org-pane:prefs:v1';

  const ROLE_LABELS = {
    governance: '总控',
    journal: '巡检',
    lead: '主管',
    work: '窗口',
    direct: '独立',
    orphan: '待核实',
  };
  const STATUS_LABELS = {
    working: '工作中',
    error: '异常',
    paused: '已暂停',
    waiting: '待命',
    unbound: '未绑定',
  };
  const FLOW_KIND_LABELS = {
    crossseat: '跨窗协作',
    propose: '提议送审',
    escalate: '升级',
    error: '报错',
    'daily-review': '日报巡检',
    digest: '周报汇总',
    receipt: '事项回执',
  };
  const WARNING_LABELS = {
    seats_json_missing: '未找到 seats.json，请先初始化 agent-kit',
    seats_json_invalid: 'seats.json 中存在格式异常条目，已跳过无效项',
    imported_registry_not_merged: '当前仅展示本地席位，未合并外部导入注册表',
    cyclic_seat_rename: '检测到循环席位改名记录，已跳过循环引用',
    governance_seat_not_registered: '策略指定的总控席位尚未在本地登记',
    duplicate_domain_lead: '存在重复的领域主管登记，已标为归属待核实',
  };

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  function localPrefs() {
    try {
      return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') || {};
    } catch {
      return {};
    }
  }

  function loadPrefs() {
    try {
      const host = window.sidecar?.loadPrefs?.();
      const raw = host ?? localPrefs();
      const seenReplyAt = raw.seenReplyAt && typeof raw.seenReplyAt === 'object' ? { ...raw.seenReplyAt } : {};
      if (host && !window.sidecar.isGlobalView) mergeSeen(localPrefs().seenReplyAt || {}, seenReplyAt);
      return {
        window: ['24h', '7d', 'open'].includes(raw.window) ? raw.window : '24h',
        tab: ['map', 'flows'].includes(raw.tab) ? raw.tab : 'map',
        collapsedDomains: Array.isArray(raw.collapsedDomains) ? raw.collapsedDomains : [],
        preferredSessions: raw.preferredSessions && typeof raw.preferredSessions === 'object' ? raw.preferredSessions : {},
        customLayout: raw.customLayout && typeof raw.customLayout === 'object' ? raw.customLayout : null,
        seenReplyAt,
      };
    } catch {
      return { window: '24h', tab: 'map', collapsedDomains: [], preferredSessions: {}, customLayout: null, seenReplyAt: {} };
    }
  }
  function savePrefs() {
    try {
      // A storage event from a sibling window may still be queued.
      mergeSeen(loadPrefs().seenReplyAt);
      const prefs = {
        window: state.window,
        tab: state.tab,
        collapsedDomains: [...state.collapsedDomains],
        preferredSessions: state.preferredSessions,
        customLayout: state.customLayout,
        seenReplyAt: state.seenReplyAt,
      };
      if (window.sidecar?.savePrefs) {
        window.sidecar.savePrefs(prefs);
        if (window.sidecar.isGlobalView) return;
        // Native preference bridges do not dispatch cross-window storage events.
        localStorage.setItem(PREF_KEY, JSON.stringify({ ...localPrefs(), seenReplyAt: prefs.seenReplyAt }));
      } else localStorage.setItem(PREF_KEY, JSON.stringify(prefs));
    } catch {
      // Ignore storage failures in restricted webviews.
    }
  }

  if (window.sidecar?.prefsReady) await window.sidecar.prefsReady;
  const saved = loadPrefs();
  const state = {
    window: saved.window,
    tab: saved.tab,
    flowFilter: 'all',
    collapsedDomains: new Set(saved.collapsedDomains),
    preferredSessions: saved.preferredSessions,
    customLayout: saved.customLayout,
    seenReplyAt: saved.seenReplyAt,
    suppressClickUntil: 0,
    interaction: null,
    graph: null,
    seatById: new Map(),
    etag: '',
    selectedSeatId: null,
    hoveredSeatId: null,
    hoveredFlowPair: null,
    detail: null,
    detailLoading: false,
    detailError: '',
    detailReqSeq: 0,
    lastTriggerEl: null,
    pollTimer: 0,
    updateTimer: 0,
    abortCtrl: null,
    streamCtrl: null,
    isFollower: false,
    evicted: false,
    streamQuery: '',
    renderedQuery: '',
    retryTimer: 0,
    retryMs: STREAM_RETRY_MS,
    backoffMs: ACTIVE_POLL_MS,
    toastTimer: 0,
    wasHidden: false,
    pageHidden: false,
    edgeRaf: 0,
  };

  // ---------- Theme Sync ----------
  function syncTheme() {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #f7f8fa)';
    document.documentElement.appendChild(probe);
    const color = getComputedStyle(probe).color;
    probe.remove();
    const nums = (color.match(/[\d.]+/g) || []).map(Number);
    if (nums.length < 3) return;
    const scale = color.startsWith('color(') ? 1 : 255;
    const [r, g, b] = nums.slice(0, 3).map(v => v / scale);
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    const next = lum < 0.5 ? 'dark' : 'light';
    if (document.documentElement.dataset.theme !== next) {
      document.documentElement.dataset.theme = next;
    }
  }
  if (!window.sidecar?.isGlobalView) {
    syncTheme();
    new MutationObserver(syncTheme).observe(document.documentElement, {
      attributes: true, attributeFilter: ['style'],
    });
  }

  // ---------- Helpers ----------
  const params = new URLSearchParams(location.search);
  const currentConv = () => window.sidecar?.conversationId || params.get('conversationId') || '';
  const globalDetailOnly = () => window.sidecar?.isGlobalView && !window.sidecar?.ui?.toggleConversation;
  const isHidden = () => state.pageHidden || document.hidden || window.innerWidth === 0 || window.innerHeight === 0;

  function showToast(text) {
    const el = $('toast');
    el.textContent = text;
    el.classList.remove('hidden');
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add('hidden'), 2400);
  }

  function relTime(iso) {
    if (!iso) return '';
    const ms = Date.parse(iso);
    if (!Number.isFinite(ms)) return '';
    const diff = Math.max(0, Date.now() - ms);
    if (diff < 60_000) return '刚刚';
    if (diff < 3_600_000) return Math.floor(diff / 60_000) + '分钟前';
    if (diff < 86_400_000) return Math.floor(diff / 3_600_000) + '小时前';
    return Math.floor(diff / 86_400_000) + '天前';
  }

  function seatName(id) {
    if (id === 'system:daily') return '定时巡检';
    return state.seatById.get(id)?.name || id;
  }

  function jumpableSessions(seat) {
    return (seat?.sessions || []).filter(s => s.canJump);
  }

  function mergeSeen(seen, target = state.seenReplyAt) {
    for (const [id, stamp] of Object.entries(seen)) {
      if (stamp > (target[id] || '')) target[id] = stamp;
    }
  }

  function hasUnreadReply(seat) {
    if (!seat || seat.isCurrent || ['working', 'error', 'unbound'].includes(seat.status)) return false;
    const replyAt = seat.lastReplyAt;
    if (!replyAt) return false;
    const seen = state.seenReplyAt[seat.id];
    if (seen) return replyAt > seen;
    const ms = Date.parse(replyAt);
    return Number.isFinite(ms) && (Date.now() - ms) <= UNREAD_FRESH_MS;
  }

  function markSeatSeen(seatId, stamp) {
    if (!stamp || state.seenReplyAt[seatId] >= stamp) return false;
    state.seenReplyAt[seatId] = stamp;
    savePrefs();
    return true;
  }

  function markCurrentSeen() {
    if (isHidden() || !document.hasFocus() || state.renderedQuery !== graphQuery()) return;
    for (const seat of state.seatById.values()) {
      if (!seat.isCurrent) continue;
      const currentSession = seat.sessions?.find(s => s.isCurrent);
      markSeatSeen(seat.id, currentSession?.lastReplyAt);
    }
  }

  function pickTargetSession(seat) {
    const jumpable = jumpableSessions(seat);
    if (!jumpable.length) return { mode: 'none', session: seat?.primarySession || null };
    const prefSid = state.preferredSessions[seat.id];
    const pref = prefSid && jumpable.find(s => s.sid === prefSid);
    return { mode: 'direct', session: pref || jumpable[0] };
  }

  function jumpToConversation(sid, label) {
    if (!sid) return;
    if (sid === currentConv()) {
      showToast('已在当前窗口');
      return;
    }
    if (window.sidecar?.ui?.toggleConversation) {
      window.sidecar.ui.toggleConversation(sid);
      showToast(`已请求切换至「${label}」`);
    } else {
      showToast(`独立预览：将打开 ${sid.slice(0, 8)}…`);
    }
  }

  function handleSeatPrimaryClick(seatId, triggerEl) {
    const seat = state.seatById.get(seatId);
    if (!seat) return;
    state.lastTriggerEl = triggerEl;
    const target = pickTargetSession(seat);
    let viewed = seat;
    if (seat.isCurrent) viewed = seat.sessions?.find(s => s.isCurrent);
    else if (seat.sessions?.length > 1) viewed = target.session;
    if (markSeatSeen(seatId, viewed?.lastReplyAt)) renderMap();
    if (globalDetailOnly()) {
      openDetail(seatId);
      showToast('全局总览页暂不支持一键切窗，已在详情展示会话 ID');
      return;
    }
    if (seat.isCurrent) {
      openDetail(seatId);
      showToast('已在当前窗口');
      return;
    }
    if (target.mode === 'direct') {
      jumpToConversation(target.session.sid, seat.name);
      if (state.selectedSeatId) openDetail(seatId);
      return;
    }
    openDetail(seatId);
    if (target.mode === 'pick') {
      showToast(`「${seat.name}」有 ${target.sessions.length} 个会话，请在详情选择`);
    } else if (seat.primarySession && seat.primarySession.harness !== 'antigravity') {
      showToast(`外部客户端 (${seat.primarySession.harness})，已在详情展示会话 ID`);
    } else {
      showToast('该席位尚未绑定可跳转的 Antigravity 对话');
    }
  }

  // ---------- Networking ----------
  async function apiFetch(path, options = {}) {
    const fn = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    return fn(path, options);
  }

  function setLiveState(mode, text) {
    const pill = $('live-pill');
    pill.classList.remove('stale', 'paused');
    if (mode === 'stale') pill.classList.add('stale');
    if (mode === 'paused') pill.classList.add('paused');
    $('live-label').textContent = text;
  }

  function graphQuery() {
    const query = new URLSearchParams({ window: state.window });
    const conv = currentConv();
    if (conv) query.set('conversationId', conv);
    return query.toString();
  }

  const tabId = globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2);
  let channel;
  let leader;
  let takeoverTimer;
  if (!window.sidecar?.isGlobalView && typeof BroadcastChannel === 'function') {
    try {
      channel = new BroadcastChannel('agent-kit-org-pane:live:v1');
      channel.onmessage = ({ data }) => receiveUpdate(data);
    } catch {
      // Some embedded views expose the API but disallow channels.
    }
  }

  function claim() {
    if (!channel) return;
    // A focus change can follow another claim in the same millisecond.
    const at = Math.max(Date.now(), (leader?.at ?? 0) + 1);
    leader = { type: 'claim', tabId, window: state.window, at };
    channel.postMessage(leader);
  }

  function shareGraph() {
    if (leader?.tabId !== tabId || !state.graph || state.renderedQuery !== state.streamQuery) return;
    channel.postMessage({ type: 'graph', tabId, window: state.window,
      data: state.graph, etag: state.etag, at: Date.now() });
  }

  function scheduleTakeover(wait) {
    clearTimeout(takeoverTimer);
    // Stagger visible siblings so the first claim cancels the other attempts.
    takeoverTimer = setTimeout(() => {
      if (state.isFollower && !isHidden() && !state.evicted) startUpdates();
    }, wait + Math.random() * 200);
  }

  function receiveUpdate(message) {
    if (!message?.tabId || message.tabId === tabId || state.evicted || isHidden()) return;
    if (message.type === 'claim') {
      // Simultaneous claimants must agree even if messages arrive out of order.
      if (leader && (leader.at > message.at ||
          (leader.at === message.at && leader.tabId > message.tabId))) {
        if (leader.tabId === tabId) {
          channel.postMessage(leader);
          shareGraph();
        }
        return;
      }
      stopUpdates();
      leader = message;
      state.isFollower = true;
      scheduleTakeover(LEADER_TIMEOUT_MS);
      setLiveState('live', '实时');
      return;
    }
    if (!state.isFollower || message.tabId !== leader?.tabId) return;
    if (message.type === 'release') {
      scheduleTakeover(0);
      return;
    }
    if (message.type !== 'heartbeat' && message.type !== 'graph') return;
    scheduleTakeover(LEADER_TIMEOUT_MS);
    if (message.type !== 'graph' || message.window !== state.window) return;

    const conv = currentConv();
    const localSession = session => ({ ...session, isCurrent: Boolean(conv && session.sid === conv) });
    const seats = message.data.seats.map(seat => {
      const sessions = (seat.sessions || []).map(localSession);
      const primarySession = seat.primarySession && localSession(seat.primarySession);
      return { ...seat, sessions, primarySession, isCurrent: sessions.some(s => s.isCurrent) };
    });
    state.streamQuery = graphQuery();
    applyGraph({ ...message.data, seats }, message.etag);
    setLiveState('live', '实时');
  }

  function applyGraph(data, etag = data.etag) {
    state.renderedQuery = state.streamQuery;
    state.graph = data;
    state.etag = etag || '';
    state.seatById = new Map((data.seats || []).map(s => [s.id, s]));
    markCurrentSeen();
    renderAll();
    shareGraph();
    if (state.selectedSeatId && state.seatById.has(state.selectedSeatId)) {
      fetchSeatDetail(state.selectedSeatId, { silent: true });
    }
  }

  function stopPolling() {
    clearTimeout(state.pollTimer);
    state.pollTimer = 0;
    state.abortCtrl?.abort();
    state.abortCtrl = null;
  }

  function stopUpdates() {
    stopPolling();
    if (state.updateTimer) clearInterval(state.updateTimer);
    state.updateTimer = 0;
    clearTimeout(takeoverTimer);
    state.isFollower = false;
    clearTimeout(state.retryTimer);
    state.retryTimer = 0;
    state.streamCtrl?.abort();
    state.streamCtrl = null;
  }

  function startUpdates() {
    stopUpdates();
    if (isHidden() || state.evicted) return;
    state.streamQuery = graphQuery();
    state.retryMs = STREAM_RETRY_MS;
    state.updateTimer = setInterval(checkUpdates, channel ? 3000 : 5000);
    if (window.sidecar?.isGlobalView) fetchGraph({ force: true });
    else {
      claim();
      openStream();
    }
  }

  async function openStream() {
    state.retryTimer = 0;
    if (isHidden() || state.evicted || state.isFollower) return;
    const ctrl = new AbortController();
    state.streamCtrl = ctrl;
    const { signal } = ctrl;
    let reader;
    let timeout;
    function reconnect() {
      if (state.streamCtrl !== ctrl) return;
      state.streamCtrl = null;
      ctrl.abort();
      if (isHidden()) return;
      state.retryTimer = setTimeout(openStream, state.retryMs);
      state.retryMs = Math.min(MAX_BACKOFF_MS, state.retryMs * 2);
      if (!state.pollTimer && !state.abortCtrl) fetchGraph();
    }
    signal.addEventListener('abort', () => {
      clearTimeout(timeout);
      reader?.cancel?.()?.catch(() => {});
    }, { once: true });
    try {
      // Some webviews buffer the entire response instead of exposing a stream.
      timeout = setTimeout(reconnect, 5000);
      const res = await apiFetch('/api/events?' + state.streamQuery, {
        headers: { Accept: 'text/event-stream' }, signal,
      });
      if (signal.aborted || !res.ok || !res.body?.getReader) return;
      reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (!signal.aborted) {
        const { done, value } = await reader.read();
        if (done || signal.aborted) break;
        buffer += decoder.decode(value, { stream: true });
        let end;
        while ((end = buffer.indexOf('\n\n')) !== -1) {
          const frame = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          const lines = frame.split('\n');
          if (lines.includes('event: evicted')) {
            state.evicted = true;
            leader = null;
            stopUpdates();
            setLiveState('paused', '待激活');
            return;
          }
          clearTimeout(timeout);
          timeout = setTimeout(reconnect, 40_000);
          if (!lines.includes('event: graph')) continue;
          if (state.streamQuery !== graphQuery()) return startUpdates();
          const data = JSON.parse(lines.find(line => line.startsWith('data:')).slice(5));
          stopPolling();
          state.retryMs = STREAM_RETRY_MS;
          applyGraph(data);
          setLiveState('live', '实时');
        }
      }
    } catch {
      // Poll while the stream is unavailable, including on malformed frames.
    } finally {
      reconnect();
    }
  }

  async function fetchGraph({ force = false } = {}) {
    if (isHidden()) {
      setLiveState('paused', '已挂起');
      return;
    }
    if (state.abortCtrl) state.abortCtrl.abort();
    const ctrl = new AbortController();
    state.abortCtrl = ctrl;

    const query = state.streamQuery;
    const label = window.sidecar?.isGlobalView ? '实时' : '轮询中';
    const headers = {};
    if (!force && state.etag) headers['If-None-Match'] = state.etag;

    try {
      const res = await apiFetch('/api/graph?' + query, {
        method: 'GET',
        headers,
        signal: ctrl.signal,
      });
      if (ctrl.signal.aborted) return;
      if (query !== graphQuery()) return startUpdates();
      if (res.status === 304) {
        state.backoffMs = hasWorkingSeat() ? ACTIVE_POLL_MS : IDLE_POLL_MS;
        setLiveState('live', label);
        if (state.selectedSeatId && state.seatById.has(state.selectedSeatId)) {
          fetchSeatDetail(state.selectedSeatId, { silent: true });
        }
        schedulePoll();
        return;
      }
      if (res.status === 401) {
        showError('鉴权失败（401）', '缺少有效的宿主 UI Token，无法读取协作数据。请在 Antigravity 内重新打开面板。');
        setLiveState('stale', '未授权');
        return;
      }
      if (!res.ok) {
        const error = await res.json().catch(() => null);
        throw new Error(error?.message || `HTTP ${res.status}`);
      }
      const data = await res.json();
      if (ctrl.signal.aborted) return;
      if (query !== graphQuery()) return startUpdates();
      if (data.unchanged) {
        setLiveState('live', label);
        schedulePoll();
        return;
      }
      applyGraph(data, res.headers.get('ETag') || data.etag);
      state.backoffMs = hasWorkingSeat() ? ACTIVE_POLL_MS : IDLE_POLL_MS;
      setLiveState('live', label);
      schedulePoll();
    } catch (err) {
      if (ctrl.signal.aborted || err.name === 'AbortError') return;
      state.backoffMs = Math.min(MAX_BACKOFF_MS, state.backoffMs * 2);
      setLiveState('stale', state.graph ? '重连中' : '加载失败');
      if (!state.graph) {
        showError('连接面板后端失败', err.message || '请确认 Sidecar 进程正在运行。');
      }
      schedulePoll();
    } finally {
      if (state.abortCtrl === ctrl) state.abortCtrl = null;
    }
  }

  function hasWorkingSeat() {
    return Boolean(state.graph?.seats?.some(s => s.status === 'working'));
  }

  function schedulePoll() {
    clearTimeout(state.pollTimer);
    state.pollTimer = 0;
    if (isHidden()) return;
    state.pollTimer = setTimeout(() => {
      state.pollTimer = 0;
      fetchGraph();
    }, state.backoffMs);
  }

  async function fetchSeatDetail(seatId, { silent = false } = {}) {
    const reqSeq = ++state.detailReqSeq;
    if (!silent) {
      state.detailLoading = true;
      state.detailError = '';
      renderDrawer();
    }
    const query = new URLSearchParams({ id: seatId });
    const conv = currentConv();
    if (conv) query.set('conversationId', conv);
    try {
      const res = await apiFetch('/api/seat?' + query.toString(), { method: 'GET' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (state.selectedSeatId !== seatId || reqSeq !== state.detailReqSeq) return;
      state.detail = data;
      state.detailLoading = false;
      state.detailError = '';
      renderDrawer();
    } catch (err) {
      if (state.selectedSeatId !== seatId || reqSeq !== state.detailReqSeq) return;
      state.detailLoading = false;
      state.detailError = err.message || '读取详情失败';
      renderDrawer();
    }
  }

  function openDetail(seatId) {
    const switched = state.selectedSeatId !== seatId;
    state.selectedSeatId = seatId;
    if (switched) {
      state.detail = null;
      state.detailError = '';
      state.detailLoading = true;
      $('drawer-jump-btn').dataset.sid = '';
      $('drawer-jump-btn').classList.add('hidden');
    }
    $('detail-drawer').classList.remove('hidden');
    updateSelectionVisuals();
    fetchSeatDetail(seatId, { silent: !switched });
  }

  function closeDetail() {
    state.selectedSeatId = null;
    state.detail = null;
    state.detailError = '';
    state.detailReqSeq++;
    $('drawer-jump-btn').dataset.sid = '';
    $('drawer-jump-btn').classList.add('hidden');
    $('detail-drawer').classList.add('hidden');
    updateSelectionVisuals();
    if (state.lastTriggerEl && document.contains(state.lastTriggerEl)) {
      state.lastTriggerEl.focus();
    }
  }

  // ---------- Rendering ----------
  function showError(title, body) {
    $('skeleton').classList.add('hidden');
    $('summary-line').textContent = '暂时无法加载席位状态';
    $('panel-map').classList.remove('active');
    $('panel-flows').classList.remove('active');
    $('empty-state').classList.add('hidden');
    $('error-title').textContent = title;
    $('error-body').textContent = body;
    $('error-state').classList.remove('hidden');
  }

  function renderAll() {
    $('skeleton').classList.add('hidden');
    $('error-state').classList.add('hidden');
    const g = state.graph;
    if (!g) return;

    const seats = g.seats || [];
    const openFlows = (g.flows || []).filter(f => f.status === 'open').length;
    $('tab-count-map').textContent = String(seats.length);
    const flowBadge = $('tab-count-flows');
    flowBadge.textContent = g.flows?.length ? String(g.flows.length) : '';
    flowBadge.classList.toggle('has-open', openFlows > 0);

    // Summary line
    const working = seats.filter(s => s.status === 'working').length;
    const errors = seats.filter(s => s.status === 'error').length;
    const blocking = seats.reduce((sum, s) => sum + (s.counts?.blockingInbox || 0), 0);
    const parts = [`共 ${seats.length} 席`];
    if (working) parts.push(`工作中 ${working}`);
    if (errors) parts.push(`异常 ${errors}`);
    if (blocking) parts.push(`阻塞 ${blocking}`);
    if (openFlows) parts.push(`待处理协作 ${openFlows}`);
    let summaryHtml = `<span>${esc(parts.join(' · '))}</span>`;
    if (g.olderOpenCount > 0 && state.window !== 'open') {
      summaryHtml += `<button type="button" class="summary-link" data-jump-open="1">另有 ${g.olderOpenCount} 条更早未闭环</button>`;
    }
    $('summary-line').innerHTML = summaryHtml;

    // Warnings
    const warnEl = $('warning-bar');
    if (g.warnings?.length) {
      warnEl.textContent = g.warnings.map(w => WARNING_LABELS[w] || w).join('；');
      warnEl.classList.remove('hidden');
    } else {
      warnEl.classList.add('hidden');
    }

    // Empty check
    if (!seats.length && !(g.pendingSeats?.length)) {
      $('empty-state').classList.remove('hidden');
      $('panel-map').classList.remove('active');
      $('panel-flows').classList.remove('active');
      return;
    }
    $('empty-state').classList.add('hidden');
    syncTabs();
    renderMap();
    renderFlows();
    if (state.selectedSeatId) renderDrawer();
  }

  function syncTabs() {
    for (const name of ['map', 'flows']) {
      const active = state.tab === name;
      $('tab-btn-' + name).classList.toggle('active', active);
      $('tab-btn-' + name).setAttribute('aria-selected', String(active));
      $('panel-' + name).classList.toggle('active', active);
    }
    for (const btn of document.querySelectorAll('.seg-btn')) {
      const active = btn.dataset.window === state.window;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', String(active));
    }
    if (state.tab === 'map') scheduleEdgeDraw();
  }

  function renderSeatCard(seat, { laneToggleDomain = '', childCount = 0 } = {}) {
    const classes = ['seat-card', `role-${seat.role}`];
    if (seat.isCurrent) classes.push('is-current');
    if (state.selectedSeatId === seat.id) classes.push('is-selected');
    if (seat.status === 'unbound') classes.push('is-unbound');

    // Keep badges minimal: hierarchy position already conveys lead/work/direct.
    const badges = [];
    if (seat.isCurrent) badges.push('<span class="role-badge current">当前</span>');
    else if (seat.role === 'governance') badges.push('<span class="role-badge governance">总控</span>');
    else if (seat.role === 'journal') badges.push('<span class="role-badge">巡检</span>');
    else if (seat.role === 'orphan') badges.push('<span class="role-badge">待核实</span>');

    const harness = seat.primarySession?.harness;
    if (harness && harness !== 'antigravity' && harness !== 'unknown') {
      badges.push(`<span class="role-badge external">${esc(harness)}</span>`);
    }

    // Surface at most ONE quiet primary signal on the card face; full counts stay in detail drawer.
    const c = seat.counts || {};
    const unread = hasUnreadReply(seat);
    if (unread) classes.push('has-unread');
    let signalHtml = '';
    if (seat.status === 'error') {
      signalHtml = '<span class="seat-signal is-alert">异常</span>';
    } else if (c.blockingInbox > 0) {
      signalHtml = `<span class="seat-signal is-alert">${c.blockingInbox} 阻塞</span>`;
    } else if (seat.status === 'working') {
      signalHtml = '<span class="seat-signal is-working">工作中</span>';
    } else if (unread) {
      signalHtml = '<span class="seat-signal is-replied">已回复</span>';
    } else if (c.inboxHandling > 0) {
      signalHtml = `<span class="seat-signal is-accent">${c.inboxHandling} 待审</span>`;
    } else if (c.pendingNotices > 0) {
      signalHtml = `<span class="seat-signal">${c.pendingNotices} 通知</span>`;
    } else if (c.todos > 0) {
      signalHtml = `<span class="seat-signal">${c.todos} 待办</span>`;
    } else if (seat.status === 'paused') {
      signalHtml = '<span class="seat-signal">已暂停</span>';
    }

    const dutyText = seat.duty || (seat.role === 'governance' ? '全局规范、记忆与窗口治理' : '点击进入窗口');
    const timeText = relTime(seat.lastActiveAt) || STATUS_LABELS[seat.status] || '';
    const collapsed = laneToggleDomain && state.collapsedDomains.has(laneToggleDomain);
    const replyAt = seat.lastReplyAt;
    const seatAction = globalDetailOnly() ? '查看详情' : '点击进入窗口';
    const jumpTip = unread
      ? `${seat.name} · 已回复 (${relTime(replyAt) || '刚刚'})，${seatAction}`
      : `${seat.name} · ${seatAction}`;

    return `
      <div class="${classes.join(' ')}" data-seat-id="${esc(seat.id)}" data-testid="seat-card">
        ${unread ? `<span class="unread-reply-dot" title="已回复 · ${esc(relTime(replyAt) || '刚刚')}，点击查看" aria-label="有新回复"></span>` : ''}
        <button type="button" class="seat-main" data-action="jump" data-seat-id="${esc(seat.id)}" title="${esc(jumpTip)}">
          <div class="seat-head">
            <span class="status-dot ${esc(seat.status)}" title="${esc(STATUS_LABELS[seat.status] || seat.status)}"></span>
            <span class="seat-name">${esc(seat.name)}</span>
            ${badges.join('')}
          </div>
          <div class="seat-sub">
            <span class="seat-duty">${esc(dutyText)}</span>
            <span class="seat-meta-right">
              ${signalHtml}
              <span class="seat-time">${esc(timeText)}</span>
            </span>
          </div>
        </button>
        <div class="seat-side">
          ${laneToggleDomain && childCount > 0 && !state.customLayout ? `
            <button type="button" class="lane-toggle-btn" data-action="toggle-domain" data-domain-id="${esc(laneToggleDomain)}" title="${collapsed ? '展开下属窗口' : '收起下属窗口'}" aria-expanded="${String(!collapsed)}">
              ${collapsed ? '▸' : '▾'}
            </button>` : ''}
          <button type="button" class="seat-info-btn" data-action="detail" data-seat-id="${esc(seat.id)}" title="查看详情" aria-label="查看 ${esc(seat.name)} 详情">ⓘ</button>
        </div>
        <div class="seat-resize-handle" data-resize-seat="${esc(seat.id)}" title="拖拽调整卡片大小" aria-hidden="true"></div>
      </div>
    `;
  }

  const GRID = 8;
  const snap = v => Math.max(0, Math.round(v / GRID) * GRID);

  function snapshotAutoLayout() {
    const canvas = $('org-canvas');
    const rect = canvas.getBoundingClientRect();
    const layout = {};
    for (const el of canvas.querySelectorAll('.seat-card[data-seat-id]')) {
      if (el.offsetParent === null) continue;
      const r = el.getBoundingClientRect();
      layout[el.dataset.seatId] = {
        x: snap(r.left - rect.left),
        y: snap(r.top - rect.top),
        w: Math.max(160, Math.round(r.width)),
        h: Math.max(48, Math.round(r.height)),
      };
    }
    return layout;
  }

  function updateFreeCanvasBounds() {
    const canvas = $('org-canvas');
    if (!state.customLayout) {
      canvas.style.minHeight = '';
      canvas.style.minWidth = '';
      return;
    }
    let maxX = 480;
    let maxY = 420;
    for (const box of Object.values(state.customLayout)) {
      if (!box) continue;
      maxX = Math.max(maxX, (box.x || 0) + (box.w || 220) + 32);
      maxY = Math.max(maxY, (box.y || 0) + (box.h || 56) + 48);
    }
    canvas.style.minWidth = maxX + 'px';
    canvas.style.minHeight = maxY + 'px';
  }

  function renderMap() {
    const g = state.graph;
    if (!g) return;
    const canvas = $('org-canvas');
    const isFree = Boolean(state.customLayout);
    canvas.classList.toggle('is-free-layout', isFree);

    if (isFree) {
      const domainById = new Map((g.domains || []).map(d => [d.id, d]));
      let maxBottom = 16;
      for (const box of Object.values(state.customLayout)) {
        if (box) maxBottom = Math.max(maxBottom, (box.y || 0) + (box.h || 56));
      }
      let nextY = maxBottom + 16;
      let layoutAdded = false;
      const cardsHtml = (g.seats || []).map(seat => {
        if (!state.customLayout[seat.id]) {
          layoutAdded = true;
          let placed = null;
          if (seat.role === 'work' && seat.domainId) {
            const domain = domainById.get(seat.domainId);
            const siblingBoxes = (domain?.childSeatIds || [])
              .filter(id => id !== seat.id && state.customLayout[id])
              .map(id => state.customLayout[id]);
            const leadBox = domain?.leadSeatId ? state.customLayout[domain.leadSeatId] : null;
            const anchors = siblingBoxes.length ? siblingBoxes : (leadBox ? [leadBox] : []);
            if (anchors.length) {
              const lowest = anchors.reduce((a, b) => ((b.y + (b.h || 56)) > (a.y + (a.h || 56)) ? b : a));
              const w = lowest.w || 230;
              const h = lowest.h || 56;
              const x = siblingBoxes.length ? lowest.x : snap(lowest.x + 16);
              const y = snap(lowest.y + h + 8);
              const shift = snap(h + 8);
              for (const box of Object.values(state.customLayout)) {
                if (!box) continue;
                const overlapsX = box.x < x + w + 24 && (box.x + (box.w || 230)) > x - 24;
                if (overlapsX && box.y >= y - 4) box.y = snap(box.y + shift);
              }
              placed = { x, y, w, h };
              maxBottom = Math.max(maxBottom, y + h);
              nextY = Math.max(nextY, maxBottom + 16);
            }
          }
          state.customLayout[seat.id] = placed || { x: 16, y: snap(nextY), w: 230, h: 56 };
          if (!placed) nextY += 72;
        }
        const box = state.customLayout[seat.id];
        return renderSeatCard(seat).replace(
          'data-testid="seat-card">',
          `data-testid="seat-card" style="left:${box.x}px;top:${box.y}px;width:${box.w}px;min-height:${box.h}px;">`
        );
      }).join('');
      if (layoutAdded) savePrefs();
      $('org-layers').innerHTML = cardsHtml;
      updateFreeCanvasBounds();
      $('map-collab-strip').classList.add('hidden');
      updateSelectionVisuals();
      scheduleEdgeDraw();
      return;
    }

    updateFreeCanvasBounds();
    const layers = [];

    const govSeat = g.governanceSeatId ? state.seatById.get(g.governanceSeatId) : null;
    const journalSeat = g.journalSeatId ? state.seatById.get(g.journalSeatId) : null;
    const domains = g.domains || [];

    // Narrow mode puts journal under CEO's tree; wide mode places journal neatly beside CEO.
    const treeBranches = [];
    if (journalSeat) {
      treeBranches.push(`<div class="tree-item org-staff-narrow">${renderSeatCard(journalSeat)}</div>`);
    }
    for (const domain of domains) {
      const lead = state.seatById.get(domain.leadSeatId);
      if (!lead) continue;
      const children = (domain.childSeatIds || []).map(id => state.seatById.get(id)).filter(Boolean);
      const collapsed = state.collapsedDomains.has(domain.id);
      treeBranches.push(`
        <div class="tree-item">
          <div class="domain-lane" data-domain-id="${esc(domain.id)}">
            ${renderSeatCard(lead, { laneToggleDomain: domain.id, childCount: children.length })}
            ${children.length ? `
              <div class="domain-children ${collapsed ? 'collapsed' : ''}">
                ${children.map(child => `<div class="tree-item">${renderSeatCard(child)}</div>`).join('')}
              </div>` : ''}
          </div>
        </div>
      `);
    }

    if (govSeat || journalSeat || treeBranches.length) {
      layers.push(`
        <div class="org-root-group">
          <div class="org-top-row">
            ${govSeat ? renderSeatCard(govSeat) : ''}
            ${journalSeat ? `<div class="org-staff-wrap org-staff-wide">${renderSeatCard(journalSeat)}</div>` : ''}
          </div>
          ${treeBranches.length ? `<div class="tree-children">${treeBranches.join('')}</div>` : ''}
        </div>
      `);
    }

    // Direct seats
    const directSeats = (g.seats || []).filter(s => s.role === 'direct');
    if (directSeats.length) {
      layers.push(`
        <div class="section-group">
          <div class="section-label"><span>独立席位</span><span>${directSeats.length}</span></div>
          <div class="section-cards">${directSeats.map(s => renderSeatCard(s)).join('')}</div>
        </div>
      `);
    }

    // Orphan seats
    const orphanSeats = (g.seats || []).filter(s => s.role === 'orphan');
    if (orphanSeats.length) {
      layers.push(`
        <div class="section-group">
          <div class="section-label"><span>归属待核实</span><span>${orphanSeats.length}</span></div>
          <div class="section-cards">${orphanSeats.map(s => renderSeatCard(s)).join('')}</div>
        </div>
      `);
    }

    // Pending seats
    if (g.pendingSeats?.length) {
      layers.push(`
        <div class="section-group">
          <div class="section-label"><span>待准入席位</span><span>${g.pendingSeats.length}</span></div>
          <div class="section-cards">
            ${g.pendingSeats.map(p => `
              <div class="seat-card is-unbound">
                <div class="seat-main">
                  <div class="seat-head">
                    <span class="status-dot unbound"></span>
                    <span class="seat-name">${esc(p.name)}</span>
                    <span class="role-badge">待准入</span>
                  </div>
                  <div class="seat-sub"><span class="seat-duty">${esc(p.id)}</span></div>
                </div>
              </div>
            `).join('')}
          </div>
        </div>
      `);
    }

    $('org-layers').innerHTML = layers.join('');

    // Keep the architecture map tab pure — full collaboration list lives in the 「协作流」 tab.
    $('map-collab-strip').classList.add('hidden');

    updateSelectionVisuals();
    scheduleEdgeDraw();
  }

  function renderFlowCard(flow) {
    const kindLabel = FLOW_KIND_LABELS[flow.kind] || flow.kind;
    const statusLabel = flow.blocking && flow.status === 'open' ? '阻塞' : flow.status === 'open' ? '待处理' : '已闭环';
    const handlerExtra = flow.handlerSeatId && flow.handlerSeatId !== flow.to
      ? `<span>经办：${esc(seatName(flow.handlerSeatId))}</span>` : '';
    return `
      <div class="flow-card ${flow.blocking && flow.status === 'open' ? 'is-blocking' : ''}" data-from="${esc(flow.from)}" data-to="${esc(flow.to)}">
        <div class="flow-route">
          <button type="button" class="flow-node-link" data-action="focus-seat" data-seat-id="${esc(flow.from)}">${esc(seatName(flow.from))}</button>
          <span class="flow-arrow">→</span>
          <button type="button" class="flow-node-link" data-action="focus-seat" data-seat-id="${esc(flow.to)}">${esc(seatName(flow.to))}</button>
          <span class="spacer"></span>
          <span class="role-badge ${flow.blocking && flow.status === 'open' ? 'external' : ''}">${esc(kindLabel)}</span>
        </div>
        ${flow.text ? `<div class="flow-text">${esc(flow.text)}</div>` : ''}
        <div class="flow-meta">
          <span>${esc(statusLabel)}</span>
          ${handlerExtra}
          <code>${esc(flow.id)}</code>
          ${flow.at ? `<span>${esc(relTime(flow.at))}</span>` : ''}
        </div>
      </div>
    `;
  }

  function renderFlows() {
    const g = state.graph;
    if (!g) return;
    let list = g.flows || [];
    if (state.flowFilter === 'open') list = list.filter(f => f.status === 'open');
    else if (state.flowFilter === 'crossseat') list = list.filter(f => f.kind === 'crossseat');
    else if (state.flowFilter === 'propose') list = list.filter(f => f.kind === 'propose');
    else if (state.flowFilter === 'alert') list = list.filter(f => f.kind === 'escalate' || f.kind === 'error');
    else if (state.flowFilter === 'other') list = list.filter(f => ['daily-review', 'digest', 'receipt'].includes(f.kind));

    const container = $('flows-list');
    if (!list.length) {
      container.innerHTML = '<div class="state-box"><p class="state-title">当前范围内没有协作记录</p><p class="state-body">可切换顶部时间范围（7天 / 未闭环）查看更早的协作事项。</p></div>';
      return;
    }
    container.innerHTML = list.map(renderFlowCard).join('');
  }

  // ---------- SVG Edge Drawing ----------
  function scheduleEdgeDraw() {
    cancelAnimationFrame(state.edgeRaf);
    state.edgeRaf = requestAnimationFrame(drawEdges);
  }

  function drawEdges() {
    const svg = $('org-svg');
    const canvas = $('org-canvas');
    const g = state.graph;
    if (!svg || !canvas || !g || state.tab !== 'map') return;

    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    svg.setAttribute('viewBox', `0 0 ${rect.width} ${rect.height}`);

    const boxes = new Map();
    for (const el of canvas.querySelectorAll('.seat-card[data-seat-id], .system-pill[data-seat-id]')) {
      if (el.offsetParent === null) continue;
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      boxes.set(el.dataset.seatId, {
        x: r.left - rect.left,
        y: r.top - rect.top,
        w: r.width,
        h: r.height,
        cx: r.left - rect.left + r.width / 2,
        cy: r.top - rect.top + r.height / 2,
        right: r.left - rect.left + r.width,
        bottom: r.top - rect.top + r.height,
      });
    }

    const isWide = window.innerWidth >= 720;
    const parts = [
      `<defs>
        ${['crossseat', 'propose', 'alert', 'review'].map(k => {
          const varName = k === 'crossseat' ? '--edge-cross' : k === 'propose' ? '--edge-propose' : k === 'alert' ? '--edge-alert' : '--edge-review';
          return `<marker id="arrow-${k}" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M1 1.5 L7 4 L1 6.5 z" fill="var(${varName})"/></marker>`;
        }).join('')}
      </defs>`,
    ];

    // 1. Structural edges:
    //    - Free canvas mode: draw ALL structural hierarchy links cleanly with 90-deg paths
    //    - Wide auto mode (>=720px): draw crisp 90-deg org bus (CEO -> Journal & L2 Domain Leads)
    let busY = null;
    if (state.customLayout) {
      for (const edge of g.structuralEdges || []) {
        const a = boxes.get(edge.from);
        const b = boxes.get(edge.to);
        if (!a || !b) continue;
        if (Math.abs(a.cy - b.cy) < 28) {
          const sx = a.cx < b.cx ? a.right : a.x;
          const ex = a.cx < b.cx ? b.x : b.right;
          parts.push(`<path class="edge-struct" d="M ${sx} ${a.cy} H ${ex}"/>`);
        } else {
          const goingDown = b.y >= a.bottom - 4;
          const sy = goingDown ? a.bottom : a.y;
          const ey = goingDown ? b.y : b.bottom;
          const midY = Math.round((sy + ey) / 2);
          const r = Math.min(6, Math.abs(midY - sy) / 2, Math.abs(ey - midY) / 2, Math.abs(b.cx - a.cx) / 2);
          const dirX = b.cx >= a.cx ? 1 : -1;
          const dirY = ey >= sy ? 1 : -1;
          const d = r >= 2
            ? `M ${a.cx} ${sy} V ${midY - dirY * r} Q ${a.cx} ${midY} ${a.cx + dirX * r} ${midY} H ${b.cx - dirX * r} Q ${b.cx} ${midY} ${b.cx} ${midY + dirY * r} V ${ey}`
            : `M ${a.cx} ${sy} V ${midY} H ${b.cx} V ${ey}`;
          parts.push(`<path class="edge-struct" d="${d}"/>`);
        }
      }
    } else if (isWide && g.governanceSeatId && boxes.has(g.governanceSeatId)) {
      const gov = boxes.get(g.governanceSeatId);
      const journal = g.journalSeatId ? boxes.get(g.journalSeatId) : null;
      if (journal && journal.x > gov.right) {
        const y = Math.round((gov.cy + journal.cy) / 2);
        parts.push(`<path class="edge-struct" d="M ${gov.right} ${y} H ${journal.x}"/>`);
      }
      const leadBoxes = (g.domains || [])
        .map(d => boxes.get(d.leadSeatId))
        .filter(Boolean)
        .sort((a, b) => a.cx - b.cx);
      if (leadBoxes.length) {
        const minLeadTop = Math.min(...leadBoxes.map(b => b.y));
        busY = Math.round(gov.bottom + (minLeadTop - gov.bottom) / 2);
        // Stem down from CEO
        parts.push(`<path class="edge-struct" d="M ${gov.cx} ${gov.bottom} V ${busY}"/>`);
        if (leadBoxes.length === 1) {
          const lb = leadBoxes[0];
          parts.push(`<path class="edge-struct" d="M ${gov.cx} ${busY} H ${lb.cx} V ${lb.y}"/>`);
        } else {
          const leftX = Math.min(gov.cx, leadBoxes[0].cx);
          const rightX = Math.max(gov.cx, leadBoxes[leadBoxes.length - 1].cx);
          parts.push(`<path class="edge-struct" d="M ${leftX} ${busY} H ${rightX}"/>`);
          for (const lb of leadBoxes) {
            parts.push(`<path class="edge-struct" d="M ${lb.cx} ${busY} V ${lb.y}"/>`);
          }
        }
      }
    }

    // 2. Focused collaboration edges: ONLY drawn when hovering/selecting a seat or flow item
    const focusId = state.hoveredSeatId || state.selectedSeatId;
    const pair = state.hoveredFlowPair;
    if (!focusId && !pair) {
      svg.innerHTML = parts.join('');
      return;
    }

    let focused = (g.collabEdges || []).filter(e => e.from !== e.to && boxes.has(e.from) && boxes.has(e.to));
    if (pair) {
      focused = focused.filter(e => e.from === pair.from && e.to === pair.to);
    } else if (focusId) {
      focused = focused.filter(e => e.from === focusId || e.to === focusId);
    }
    focused = focused
      .sort((a, b) => (b.openCount - a.openCount) || (b.totalCount - a.totalCount))
      .slice(0, 4);

    const gutterBase = rect.width - 16;
    focused.forEach((edge, idx) => {
      const a = boxes.get(edge.from);
      const b = boxes.get(edge.to);
      const markerKey = edge.kind === 'crossseat' ? 'crossseat'
        : edge.kind === 'propose' ? 'propose'
        : (edge.kind === 'escalate' || edge.kind === 'error') ? 'alert'
        : 'review';

      let d;
      if (isWide && Math.abs(a.cx - b.cx) > 60) {
        // Orthogonal routing strictly through open horizontal corridor (never slashing diagonally across cards)
        const goingDown = b.y > a.bottom;
        const goingUp = a.y > b.bottom;
        const offset = (idx - (focused.length - 1) / 2) * 5;
        if (Math.abs(a.cy - b.cy) < 28) {
          // Same horizontal row (e.g., CEO <-> CEO助理)
          const sx = a.cx < b.cx ? a.right + 2 : a.x - 2;
          const ex = a.cx < b.cx ? b.x - 3 : b.right + 3;
          const y = a.cy + offset;
          d = `M ${sx} ${y} H ${ex}`;
        } else {
          const sx = a.cx + offset;
          const ex = b.cx + offset;
          const sy = goingDown ? a.bottom + 1 : goingUp ? a.y - 1 : a.bottom + 1;
          const ey = goingDown ? b.y - 3 : goingUp ? b.bottom + 3 : b.y - 3;
          const midY = busY !== null ? busY + offset : Math.round((sy + ey) / 2) + offset;
          const r = Math.min(6, Math.abs(midY - sy) / 2, Math.abs(ey - midY) / 2, Math.abs(ex - sx) / 2);
          const dirX = ex >= sx ? 1 : -1;
          const dirY1 = midY >= sy ? 1 : -1;
          const dirY2 = ey >= midY ? 1 : -1;
          if (r >= 2) {
            d = `M ${sx} ${sy} V ${midY - dirY1 * r} Q ${sx} ${midY} ${sx + dirX * r} ${midY} H ${ex - dirX * r} Q ${ex} ${midY} ${ex} ${midY + dirY2 * r} V ${ey}`;
          } else {
            d = `M ${sx} ${sy} V ${midY} H ${ex} V ${ey}`;
          }
        }
      } else {
        // Same column or narrow sidebar: crisp right-gutter orthogonal bracket
        const sx = a.right + 2;
        const sy = a.cy;
        const ex = b.right + 3;
        const ey = b.cy;
        const laneX = Math.min(rect.width - 3, Math.max(a.right, b.right) + 8 + idx * 4.5, gutterBase + idx * 4);
        const r = Math.min(6, Math.abs(ey - sy) / 2);
        const dir = ey >= sy ? 1 : -1;
        d = `M ${sx} ${sy} H ${laneX - r} Q ${laneX} ${sy} ${laneX} ${sy + dir * r} V ${ey - dir * r} Q ${laneX} ${ey} ${laneX - r} ${ey} H ${ex}`;
      }

      const cls = [
        'edge-collab',
        `kind-${edge.kind}`,
        edge.openCount === 0 ? 'is-closed' : '',
      ].filter(Boolean).join(' ');

      parts.push(`<path class="${cls}" d="${d}" marker-end="url(#arrow-${markerKey})"/>`);
    });

    svg.innerHTML = parts.join('');
  }

  function updateSelectionVisuals() {
    const focusId = state.hoveredSeatId || state.selectedSeatId;
    const pair = state.hoveredFlowPair;
    const related = new Set();
    if (pair) {
      related.add(pair.from);
      related.add(pair.to);
    } else if (focusId && state.graph) {
      related.add(focusId);
      for (const e of state.graph.collabEdges || []) {
        if (e.from === focusId) related.add(e.to);
        if (e.to === focusId) related.add(e.from);
      }
    }
    const shouldDim = Boolean((pair || focusId) && related.size > 1);
    for (const card of document.querySelectorAll('.seat-card[data-seat-id]')) {
      const id = card.dataset.seatId;
      card.classList.toggle('is-selected', id === state.selectedSeatId);
      card.classList.toggle('is-dimmed', shouldDim && !related.has(id));
    }
    scheduleEdgeDraw();
  }

  // ---------- Detail Drawer ----------
  function renderDrawer() {
    const seatId = state.selectedSeatId;
    if (!seatId) return;
    const seat = state.detail?.seat || state.seatById.get(seatId);
    if (!seat) return;

    $('drawer-status-dot').className = `status-dot ${seat.status}`;
    $('drawer-title').textContent = seat.name;
    $('drawer-role').textContent = ROLE_LABELS[seat.role] || seat.role;

    const jumpBtn = $('drawer-jump-btn');
    const target = pickTargetSession(seat);
    if (seat.isCurrent || globalDetailOnly()) {
      jumpBtn.classList.add('hidden');
    } else if (target.mode === 'direct') {
      jumpBtn.textContent = '打开窗口';
      jumpBtn.dataset.sid = target.session.sid;
      jumpBtn.classList.remove('hidden');
    } else {
      jumpBtn.classList.add('hidden');
    }

    const body = $('drawer-body');
    if (state.detailLoading && !state.detail) {
      body.innerHTML = '<p class="detail-text">正在加载详情…</p>';
      return;
    }
    if (state.detailError && !state.detail) {
      body.innerHTML = `<p class="detail-text">${esc(state.detailError)}</p>`;
      return;
    }
    const d = state.detail || {};
    const sections = [];

    // Duty & meta
    sections.push(`
      <div class="detail-section">
        <h3 class="detail-heading">职责与状态</h3>
        <p class="detail-text">${esc(seat.duty || '未设职责')}</p>
        <div class="flow-meta">
          <span>状态：${esc(STATUS_LABELS[seat.status] || seat.status)}</span>
          ${seat.registryName && seat.registryName !== seat.name ? `<span>席位名：${esc(seat.registryName)}</span>` : ''}
          ${seat.lastActiveAt ? `<span>最近活跃：${esc(relTime(seat.lastActiveAt))}</span>` : ''}
          <code>${esc(seat.id)}</code>
        </div>
      </div>
    `);

    // Sessions
    const sessions = seat.sessions || [];
    const prefSid = state.preferredSessions[seat.id];
    sections.push(`
      <div class="detail-section">
        <h3 class="detail-heading">关联会话（${sessions.length}）</h3>
        ${sessions.length ? `
          <div class="detail-list">
            ${sessions.map(s => {
              const isPref = prefSid === s.sid;
              return `
                <div class="session-row">
                  <div class="session-info">
                    ${s.conversationTitle ? `<span class="session-title">${esc(s.conversationTitle)}</span>` : ''}
                    <span class="session-sid">${esc(s.sid)}</span>
                    <span class="session-meta">
                      ${esc(s.harness)} · ${esc(STATUS_LABELS[s.status] || s.status)}
                      ${s.bound ? ' · 已绑定' : ''}
                      ${s.isCurrent ? ' · 当前窗口' : ''}
                      ${isPref ? ' · 首选' : ''}
                      ${s.lastActiveAt ? ' · ' + esc(relTime(s.lastActiveAt)) : ''}
                    </span>
                  </div>
                  ${s.canJump && !s.isCurrent && !globalDetailOnly()
                    ? `<button type="button" class="btn-secondary" data-action="pick-session" data-seat-id="${esc(seat.id)}" data-sid="${esc(s.sid)}">打开</button>`
                    : `<button type="button" class="btn-secondary" data-action="copy-sid" data-sid="${esc(s.sid)}">复制ID</button>`}
                </div>
              `;
            }).join('')}
          </div>
        ` : '<p class="detail-text">尚未绑定会话，无法直接跳转。</p>'}
      </div>
    `);

    // Todos
    if (d.todos?.length) {
      sections.push(`
        <div class="detail-section">
          <h3 class="detail-heading">待办（${d.todos.length}）</h3>
          <div class="detail-list">
            ${d.todos.map(t => `
              <div class="detail-item">
                <span>${esc(t.title)}</span>
                <div class="flow-meta">
                  ${t.due ? `<span>截止 ${esc(t.due)}</span>` : ''}
                  ${t.waiting ? `<span>等待 ${esc(t.waiting)}</span>` : ''}
                  ${t.after ? `<span>依赖 ${esc(t.after)}</span>` : ''}
                </div>
              </div>
            `).join('')}
          </div>
        </div>
      `);
    }

    // Pending Notices
    if (d.pendingNotices?.length) {
      sections.push(`
        <div class="detail-section">
          <h3 class="detail-heading">待投递通知（${d.pendingNotices.length}）</h3>
          <div class="detail-list">
            ${d.pendingNotices.map(n => `
              <div class="detail-item">
                <div class="detail-item-row">
                  <span class="role-badge">${esc(n.label)}</span>
                  <span class="seat-time">${esc(relTime(n.at))}</span>
                </div>
                <span>${esc(n.text)}</span>
              </div>
            `).join('')}
          </div>
        </div>
      `);
    }

    // Inbox Handling / Initiated / Errors
    const inboxItems = [...(d.inboxHandling || []), ...(d.inboxInitiated || [])];
    const uniqueInbox = [...new Map(inboxItems.map(i => [i.id, i])).values()];
    if (uniqueInbox.length || d.openErrors?.length) {
      sections.push(`
        <div class="detail-section">
          <h3 class="detail-heading">未闭环治理与异常（${uniqueInbox.length + (d.openErrors?.length || 0)}）</h3>
          <div class="detail-list">
            ${uniqueInbox.map(i => `
              <div class="detail-item">
                <div class="detail-item-row">
                  <span><code>${esc(i.id)}</code> ${esc(FLOW_KIND_LABELS[i.kind] || i.kind)}</span>
                  <span class="seat-time">${esc(relTime(i.at))}</span>
                </div>
                <span>${esc(i.text)}</span>
              </div>
            `).join('')}
            ${(d.openErrors || []).map(e => `
              <div class="detail-item">
                <div class="detail-item-row">
                  <span><code>${esc(e.id)}</code> 报错 ×${e.count}</span>
                  <span class="seat-time">${esc(relTime(e.at))}</span>
                </div>
                <span>${esc(e.said || e.context || e.source)}</span>
              </div>
            `).join('')}
          </div>
        </div>
      `);
    }

    // Recent Journal Turns
    if (d.recentTurns?.length) {
      sections.push(`
        <div class="detail-section">
          <h3 class="detail-heading">最近工作轮次（${d.recentTurns.length}）</h3>
          <div class="detail-list">
            ${d.recentTurns.slice(0, 5).map(t => `
              <div class="detail-item">
                <div class="detail-item-row">
                  <span class="seat-time">${esc(relTime(t.end || t.start) || t.start)}</span>
                  <span class="seat-time">${t.nwrites ? `改 ${t.nwrites} 文件` : ''}${t.commits ? ` · ${t.commits} 提交` : ''}</span>
                </div>
                ${t.prompt ? `<span>${esc(t.prompt)}</span>` : ''}
                ${t.reply ? `<span class="session-meta">${esc(t.reply)}</span>` : ''}
              </div>
            `).join('')}
          </div>
        </div>
      `);
    }

    body.innerHTML = sections.join('');
  }

  // ---------- Event Delegation ----------
  document.addEventListener('click', e => {
    const winBtn = e.target.closest('.seg-btn[data-window]');
    if (winBtn) {
      state.window = winBtn.dataset.window;
      state.etag = '';
      savePrefs();
      syncTabs();
      startUpdates();
      return;
    }

    const tabBtn = e.target.closest('.tab[data-tab]');
    if (tabBtn) {
      state.tab = tabBtn.dataset.tab;
      savePrefs();
      syncTabs();
      return;
    }

    const switchTab = e.target.closest('[data-switch-tab]');
    if (switchTab) {
      state.tab = switchTab.dataset.switchTab;
      savePrefs();
      syncTabs();
      return;
    }

    if (e.target.closest('[data-jump-open]')) {
      state.window = 'open';
      state.etag = '';
      savePrefs();
      syncTabs();
      startUpdates();
      return;
    }

    const chip = e.target.closest('.chip[data-kind]');
    if (chip) {
      state.flowFilter = chip.dataset.kind;
      for (const el of document.querySelectorAll('.chip[data-kind]')) {
        el.classList.toggle('active', el === chip);
      }
      renderFlows();
      return;
    }

    const actionEl = e.target.closest('[data-action]');
    if (!actionEl) return;
    const action = actionEl.dataset.action;

    if (action === 'jump') {
      if (Date.now() < state.suppressClickUntil) return;
      handleSeatPrimaryClick(actionEl.dataset.seatId, actionEl);
    } else if (action === 'detail') {
      state.lastTriggerEl = actionEl;
      if (state.selectedSeatId === actionEl.dataset.seatId) closeDetail();
      else openDetail(actionEl.dataset.seatId);
    } else if (action === 'toggle-domain') {
      const domId = actionEl.dataset.domainId;
      if (state.collapsedDomains.has(domId)) state.collapsedDomains.delete(domId);
      else state.collapsedDomains.add(domId);
      savePrefs();
      renderMap();
    } else if (action === 'focus-seat') {
      const id = actionEl.dataset.seatId;
      if (state.seatById.has(id)) {
        state.tab = 'map';
        savePrefs();
        syncTabs();
        openDetail(id);
      }
    } else if (action === 'pick-session') {
      const seatId = actionEl.dataset.seatId;
      const sid = actionEl.dataset.sid;
      state.preferredSessions[seatId] = sid;
      savePrefs();
      jumpToConversation(sid, seatName(seatId));
      renderDrawer();
    } else if (action === 'copy-sid') {
      const sid = actionEl.dataset.sid;
      if (navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(sid).then(() => showToast('已复制会话 ID')).catch(() => showToast(sid));
      } else {
        showToast(sid);
      }
    }
  });

  $('org-layers').addEventListener('mouseover', e => {
    const card = e.target.closest('.seat-card[data-seat-id]');
    const next = card?.dataset.seatId || null;
    if (next !== state.hoveredSeatId) {
      state.hoveredSeatId = next;
      updateSelectionVisuals();
    }
  });
  $('org-layers').addEventListener('mouseleave', () => {
    if (state.hoveredSeatId) {
      state.hoveredSeatId = null;
      updateSelectionVisuals();
    }
  });
  $('map-collab-strip').addEventListener('mouseover', e => {
    const card = e.target.closest('.flow-card[data-from][data-to]');
    const next = card ? { from: card.dataset.from, to: card.dataset.to } : null;
    if (next?.from !== state.hoveredFlowPair?.from || next?.to !== state.hoveredFlowPair?.to) {
      state.hoveredFlowPair = next;
      updateSelectionVisuals();
    }
  });
  $('map-collab-strip').addEventListener('mouseleave', () => {
    if (state.hoveredFlowPair) {
      state.hoveredFlowPair = null;
      updateSelectionVisuals();
    }
  });

  $('drawer-close-btn').addEventListener('click', closeDetail);
  $('drawer-jump-btn').addEventListener('click', () => {
    const sid = $('drawer-jump-btn').dataset.sid;
    const seat = state.selectedSeatId ? state.seatById.get(state.selectedSeatId) : null;
    if (!sid || !seat || seat.isCurrent) return;
    if (!seat.sessions?.some(s => s.sid === sid && s.canJump)) return;
    jumpToConversation(sid, seat.name);
  });
  function retryGraph() {
    state.evicted = false;
    window.sidecar?.retryConnection?.();
    if (!state.graph) setLiveState('stale', '重连中');
    startUpdates();
  }
  $('refresh-btn').addEventListener('click', retryGraph);
  $('retry-btn').addEventListener('click', retryGraph);
  $('reset-layout-btn').addEventListener('click', () => {
    state.customLayout = null;
    savePrefs();
    renderMap();
    showToast('已恢复自动布局');
  });

  // ---------- Drag & Resize Cards (Hold-to-Drag) ----------
  const HOLD_TO_DRAG_MS = 280;
  const HOLD_CANCEL_PX = 8;

  function clearInteractionTimer(it) {
    if (it?.holdTimer) {
      clearTimeout(it.holdTimer);
      it.holdTimer = 0;
    }
  }

  function activateDrag(it) {
    if (!it || it.active || state.interaction !== it) return;
    if (!state.customLayout) {
      state.customLayout = snapshotAutoLayout();
      renderMap();
    }
    const box = state.customLayout[it.seatId];
    if (!box) {
      clearInteractionTimer(it);
      state.interaction = null;
      return;
    }
    it.origX = box.x;
    it.origY = box.y;
    it.active = true;
    const card = $('org-layers').querySelector(`.seat-card[data-seat-id="${CSS.escape(it.seatId)}"]`);
    if (card) card.classList.add('is-dragging');
  }

  $('org-layers').addEventListener('pointerdown', e => {
    if (e.button !== 0 || state.tab !== 'map') return;
    finishInteraction();
    const resizeEl = e.target.closest('.seat-resize-handle[data-resize-seat]');
    if (resizeEl) {
      e.preventDefault();
      const seatId = resizeEl.dataset.resizeSeat;
      if (!state.customLayout) {
        state.customLayout = snapshotAutoLayout();
        renderMap();
      }
      const box = state.customLayout[seatId];
      if (!box) return;
      state.interaction = {
        mode: 'resize',
        seatId,
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        origW: box.w,
        origH: box.h,
        active: true,
        holdTimer: 0,
      };
      const card = $('org-layers').querySelector(`.seat-card[data-seat-id="${CSS.escape(seatId)}"]`);
      if (card) card.classList.add('is-resizing');
      return;
    }

    // Double-click / rapid multi-click must never enter drag mode.
    if (e.detail > 1) return;
    if (e.target.closest('.seat-info-btn, .lane-toggle-btn')) return;
    const card = e.target.closest('.seat-card[data-seat-id]');
    if (!card) return;
    const seatId = card.dataset.seatId;
    const it = {
      mode: 'drag',
      seatId,
      pointerId: e.pointerId,
      startX: e.clientX,
      startY: e.clientY,
      origX: state.customLayout?.[seatId]?.x ?? 0,
      origY: state.customLayout?.[seatId]?.y ?? 0,
      active: false,
      holdTimer: 0,
    };
    it.holdTimer = setTimeout(() => {
      it.holdTimer = 0;
      activateDrag(it);
    }, HOLD_TO_DRAG_MS);
    state.interaction = it;
  });

  window.addEventListener('pointermove', e => {
    const it = state.interaction;
    if (!it) return;
    if (it.pointerId !== undefined && e.pointerId !== it.pointerId) return;
    if ((e.buttons & 1) === 0) {
      finishInteraction();
      return;
    }
    const dx = e.clientX - it.startX;
    const dy = e.clientY - it.startY;
    if (it.mode === 'drag' && !it.active) {
      // Moving before the hold delay completes cancels drag so clicks/scrolls never misfire.
      if (Math.hypot(dx, dy) > HOLD_CANCEL_PX) {
        clearInteractionTimer(it);
        state.interaction = null;
      }
      return;
    }
    if (!it.active || !state.customLayout?.[it.seatId]) return;
    const box = state.customLayout[it.seatId];
    const card = $('org-layers').querySelector(`.seat-card[data-seat-id="${CSS.escape(it.seatId)}"]`);
    if (!card) return;

    if (it.mode === 'drag') {
      box.x = snap(it.origX + dx);
      box.y = snap(it.origY + dy);
      card.style.left = box.x + 'px';
      card.style.top = box.y + 'px';
    } else if (it.mode === 'resize') {
      box.w = Math.min(480, Math.max(152, snap(it.origW + dx)));
      box.h = Math.min(220, Math.max(48, snap(it.origH + dy)));
      card.style.width = box.w + 'px';
      card.style.minHeight = box.h + 'px';
    }
    updateFreeCanvasBounds();
    scheduleEdgeDraw();
  });

  function finishInteraction() {
    const it = state.interaction;
    if (!it) return;
    clearInteractionTimer(it);
    state.interaction = null;
    if (!it.active) return;
    state.suppressClickUntil = Date.now() + 240;
    for (const el of document.querySelectorAll('.seat-card.is-dragging, .seat-card.is-resizing')) {
      el.classList.remove('is-dragging', 'is-resizing');
    }
    savePrefs();
    scheduleEdgeDraw();
  }
  window.addEventListener('pointerup', finishInteraction);
  window.addEventListener('pointercancel', finishInteraction);
  window.addEventListener('blur', finishInteraction);

  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && state.selectedSeatId) closeDetail();
  });

  window.addEventListener('org-pane:mock-jump', e => {
    showToast(`预览模式：已模拟切换至 ${String(e.detail?.conversationId || '').slice(0, 8)}…`);
  });

  // ---------- Visibility, Focus & Cross-Tab Sync ----------
  function syncPrefsFromStorage() {
    const fresh = loadPrefs();
    state.collapsedDomains = new Set(fresh.collapsedDomains);
    state.preferredSessions = fresh.preferredSessions;
    state.customLayout = fresh.customLayout;
    mergeSeen(fresh.seenReplyAt);
    if (state.graph) renderAll();
  }

  function refreshIfVisible(activate = false) {
    if (isHidden()) return;
    state.wasHidden = false;
    if (activate) state.evicted = false;
    if (state.evicted || (state.isFollower && !activate)) return;
    if (!window.sidecar?.isGlobalView) syncPrefsFromStorage();
    if (state.streamQuery !== graphQuery()) return startUpdates();
    markCurrentSeen();
    if (window.sidecar?.isGlobalView) return state.updateTimer ? fetchGraph() : startUpdates();
    if (!state.streamCtrl && !state.retryTimer) return startUpdates();
    if (activate) claim();
  }

  function pauseUpdates() {
    state.wasHidden = true;
    stopUpdates();
    if (leader?.tabId === tabId) channel.postMessage({ type: 'release', tabId });
    leader = null;
    setLiveState('paused', '已挂起');
  }

  function handleVisibility() {
    if (isHidden()) return pauseUpdates();
    if (state.wasHidden) refreshIfVisible();
    if (state.tab === 'map') scheduleEdgeDraw();
  }

  window.addEventListener('storage', e => {
    if (e.key === PREF_KEY) syncPrefsFromStorage();
  });
  window.addEventListener('focus', () => refreshIfVisible(true));
  window.addEventListener('pageshow', () => {
    state.pageHidden = false;
    refreshIfVisible();
  });
  window.addEventListener('resize', handleVisibility);
  document.addEventListener('visibilitychange', () => {
    if (isHidden()) pauseUpdates();
    else refreshIfVisible(true);
  });
  function leavePage() {
    state.pageHidden = true;
    pauseUpdates();
  }
  window.addEventListener('pagehide', leavePage);
  window.addEventListener('beforeunload', leavePage);
  new ResizeObserver(handleVisibility).observe(document.documentElement);
  new ResizeObserver(() => {
    if (state.tab === 'map') scheduleEdgeDraw();
  }).observe($('org-canvas'));
  // Heartbeat independently of SSE (unchanged graphs may be silent for 25 seconds).
  function checkUpdates() {
    if (isHidden()) return pauseUpdates();
    if (state.evicted || state.isFollower) return;
    if (state.streamQuery !== graphQuery() ||
        (!state.streamCtrl && !state.retryTimer && !state.pollTimer && !state.abortCtrl)) {
      refreshIfVisible();
    } else if (leader?.tabId === tabId) {
      channel.postMessage({ type: 'heartbeat', tabId, at: Date.now() });
    }
  }

  // Boot
  syncTabs();
  state.wasHidden = isHidden();
  if (!state.wasHidden) startUpdates();
})();
