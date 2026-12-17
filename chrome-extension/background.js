// Recovery worker and operator-status store for the extension popup.
const STORAGE_KEY = "iqOperatorStateV2";
const LEGACY_KEYS = ["iqOperatorStateV1", "iqTabBridgePortsV1"];
const OFFLINE_AFTER_MS = 15000;

async function cleanupLegacyState() {
  try {
    await chrome.storage.session.remove(LEGACY_KEYS);
  } catch {
    // Legacy cleanup is best-effort.
  }
}

async function reloadIqTabs() {
  try {
    const tabs = await chrome.tabs.query({ url: "*://*.iqoption.com/*" });
    for (const tab of tabs) {
      if (typeof tab.id !== "number") continue;
      try {
        await chrome.tabs.reload(tab.id);
      } catch {
        // A closed or restricted tab must not break extension startup.
      }
    }
  } catch {
    // Tab refresh is best-effort; manual page reload still works.
  }
}

async function readState() {
  try {
    const got = await chrome.storage.session.get(STORAGE_KEY);
    return got[STORAGE_KEY] || {};
  } catch {
    return {};
  }
}

async function patchState(patch) {
  const current = await readState();
  const next = { ...current, ...patch };
  try {
    await chrome.storage.session.set({ [STORAGE_KEY]: next });
  } catch {
    // Storage failure must never break message forwarding.
  }
  await updateBadge(next);
  return next;
}

function badgeFor(state) {
  const runner = state && state.runner;
  if (!runner || !runner.status) {
    return { text: "OFF", color: "#6b7280" };
  }
  if (Date.now() - Number(runner.received_at || 0) > OFFLINE_AFTER_MS) {
    return { text: "OFF", color: "#6b7280" };
  }
  const status = runner.status.state;
  if (["needs_manual_recovery", "halted", "error"].includes(status)) {
    return { text: "ERR", color: "#dc2626" };
  }
  if (["stopping", "stopped"].includes(status)) {
    return { text: "STOP", color: "#d97706" };
  }
  if (["warming_up", "waiting_for_feed", "market_closed"].includes(status)) {
    return { text: "WAIT", color: "#d97706" };
  }
  if (["live_trading", "trading"].includes(status)) {
    return { text: "LIVE", color: "#16a34a" };
  }
  if (status === "ready_waiting_event") {
    return { text: "OK", color: "#2563eb" };
  }
  return { text: "?", color: "#6b7280" };
}

async function updateBadge(state) {
  try {
    const current = state || (await readState());
    const { text, color } = badgeFor(current);
    if (chrome.action && chrome.action.setBadgeText) {
      await chrome.action.setBadgeText({ text });
      await chrome.action.setBadgeBackgroundColor({ color });
    }
  } catch {
    // Badge is optional; status storage still works.
  }
}

async function handleContentMessage(message, sender) {
  const now = Date.now();
  const tab = sender && sender.tab ? sender.tab : null;
  if (message.action === "system_status") {
    const status = message.status || null;
    const patch = {};
    const bridgeMeta = {
      bridge_connected: Boolean(message.bridge_connected),
      bridge_configured: Boolean(message.bridge_configured),
      bridge_port: message.bridge_port || null,
      bridge_url: message.bridge_url || null,
    };
    if (status && status.daemon_only) {
      // Daemon-only heartbeat: keep the collection card alive even when no
      // runner process is active; do not refresh the runner heartbeat age.
      patch.daemon = {
        collection: status.daemon_collection || null,
        daemon: status.daemon || null,
        runner_runs: Array.isArray(status.runner_runs) ? status.runner_runs : [],
        runner_count: Number(status.runner_count || 0),
        halted: Boolean(status.halted),
        received_at: now,
        ...bridgeMeta,
        tab_id: tab && typeof tab.id === "number" ? tab.id : null,
      };
    } else {
      patch.runner = {
        status,
        received_at: now,
        frames_forwarded: Number(message.frames_forwarded || 0),
        last_frame_at: message.last_frame_at || null,
        tab_id: tab && typeof tab.id === "number" ? tab.id : null,
        ...bridgeMeta,
      };
      if (status && (status.daemon || status.daemon_collection)) {
        patch.daemon = {
          collection: status.daemon_collection || null,
          daemon: status.daemon || null,
          runner_runs: Array.isArray(status.runner_runs) ? status.runner_runs : [],
          runner_count: Number(status.runner_count || 0),
          halted: Boolean(status.halted),
          received_at: now,
          ...bridgeMeta,
          tab_id: tab && typeof tab.id === "number" ? tab.id : null,
        };
      }
    }
    await patchState(patch);
    return;
  }
  if (message.action === "bridge_state") {
    await patchState({
      bridge: {
        connected: Boolean(message.connected),
        configured: Boolean(message.bridge_configured),
        port: message.bridge_port || null,
        url: message.bridge_url || null,
        error: message.error || null,
        last_connected_at: message.last_connected_at || null,
        at: now,
      },
    });
    return;
  }
  if (message.action === "page_status") {
    await patchState({
      page: {
        t: message.t || null,
        socket: message.socket || "unknown",
        last_message_age_ms: message.last_message_age_ms ?? null,
        visibility: message.visibility || "unknown",
        received_at: now,
        tab_id: tab && typeof tab.id === "number" ? tab.id : null,
      },
    });
    return;
  }
  if (message.action === "content_health") {
    await patchState({
      health: {
        bridge_connected: Boolean(message.bridge_connected),
        bridge_configured: Boolean(message.bridge_configured),
        bridge_port: message.bridge_port || null,
        bridge_url: message.bridge_url || null,
        frames_forwarded: Number(message.frames_forwarded || 0),
        last_frame_at: message.last_frame_at || null,
        bridge_error: message.bridge_error || null,
        last_connected_at: message.last_connected_at || null,
        received_at: now,
      },
    });
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.source !== "IQ_CONTENT") {
    return;
  }
  if (message.action === "reload_tab") {
    const tabId = sender && sender.tab && sender.tab.id;
    if (typeof tabId !== "number") {
      if (sendResponse) {
        sendResponse({ ok: false, reason: "no_tab" });
      }
      return;
    }
    try {
      chrome.tabs.reload(tabId);
      if (sendResponse) {
        sendResponse({ ok: true, tab_id: tabId });
      }
    } catch (error) {
      if (sendResponse) {
        sendResponse({ ok: false, reason: String(error) });
      }
    }
    return;
  }
  handleContentMessage(message, sender)
    .then(() => {
      if (sendResponse) sendResponse({ ok: true });
    })
    .catch((error) => {
      if (sendResponse) sendResponse({ ok: false, reason: String(error) });
    });
  return true;
});

function ensureSweepAlarm() {
  try {
    if (chrome.alarms && chrome.alarms.create) {
      chrome.alarms.create("iq-status-sweep", { periodInMinutes: 0.5 });
    }
  } catch {
    // Ignore if alarms are unavailable.
  }
}

chrome.runtime.onInstalled.addListener(() => {
  cleanupLegacyState();
  ensureSweepAlarm();
  updateBadge();
  // An extension reload invalidates content scripts already injected into open
  // tabs. Refresh IQ Option tabs so the new content script connects to the
  // bridge without leaving the user with silently stale tabs.
  reloadIqTabs();
});
chrome.runtime.onStartup.addListener(() => {
  cleanupLegacyState();
  ensureSweepAlarm();
  updateBadge();
});
cleanupLegacyState();
if (chrome.alarms && chrome.alarms.onAlarm) {
  chrome.alarms.onAlarm.addListener(() => {
    updateBadge();
  });
}
if (chrome.windows && chrome.windows.onRemoved) {
  chrome.windows.onRemoved.addListener(async (windowId) => {
    try {
      const stored = await chrome.storage.session.get("iqDashboardWindowId");
      if (stored.iqDashboardWindowId === windowId) {
        await chrome.storage.session.remove("iqDashboardWindowId");
      }
    } catch {
      // Window bookkeeping is best-effort.
    }
  });
}
if (chrome.windows && chrome.windows.onBoundsChanged) {
  chrome.windows.onBoundsChanged.addListener(async (window) => {
    try {
      const stored = await chrome.storage.session.get("iqDashboardWindowId");
      if (stored.iqDashboardWindowId !== window.id) {
        return;
      }
      await chrome.storage.session.set({
        iqDashboardBounds: {
          left: window.left,
          top: window.top,
          width: window.width,
          height: window.height,
        },
      });
    } catch {
      // Window bookkeeping is best-effort.
    }
  });
}
ensureSweepAlarm();
