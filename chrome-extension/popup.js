const STORAGE_KEY = "iqOperatorStateV2";
const DASHBOARD_WINDOW_KEY = "iqDashboardWindowId";
const DASHBOARD_BOUNDS_KEY = "iqDashboardBounds";
const BRIDGE_PORT_KEY = "iqBridgePort";
const OFFLINE_AFTER_MS = 15000;
const DAEMON_OFFLINE_AFTER_MS = 30000;
const PAGE_SAMPLE_STALE_MS = 35000;
const DASHBOARD_DEFAULT_WIDTH = 460;
const DASHBOARD_DEFAULT_HEIGHT = 760;

let bridgePort = null;

function parseBridgePort(value) {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  const port = Number(value);
  if (Number.isInteger(port) && port >= 1 && port <= 65535) {
    return port;
  }
  return null;
}

function syncBridgePortUi(note) {
  const input = byId("bridgePortInput");
  if (input && document.activeElement !== input) {
    input.value = bridgePort === null ? "" : String(bridgePort);
  }
  const headerPort = byId("headerBridgePort");
  if (headerPort) {
    headerPort.textContent = bridgePort === null ? "port —" : `port ${bridgePort}`;
  }
  const status = byId("bridgePortStatus");
  if (status) {
    status.textContent =
      note ||
      (bridgePort === null
        ? "Set 8766 for live, 8767 for gold demo"
        : `ws://127.0.0.1:${bridgePort}`);
  }
  const card = byId("bridgeConfigCard");
  if (card) {
    card.className = `card bridge-card${bridgePort === null ? " needs-config" : ""}`;
  }
  const pill = byId("bridgeConfigPill");
  if (pill) {
    pill.textContent = bridgePort === null ? "not configured" : `port ${bridgePort}`;
    pill.className = `mini-pill ${bridgePort === null ? "warn" : "good"}`;
  }
}

async function loadBridgePortSetting() {
  try {
    const got = await chrome.storage.local.get(BRIDGE_PORT_KEY);
    bridgePort = parseBridgePort(got[BRIDGE_PORT_KEY]);
  } catch {
    bridgePort = null;
  }
  syncBridgePortUi();
}

async function saveBridgePortSetting() {
  const input = byId("bridgePortInput");
  const raw = parseBridgePort(input ? input.value : null);
  if (raw === null) {
    setText("bridgePortStatus", "enter port 1-65535");
    return;
  }
  try {
    await chrome.storage.local.set({ [BRIDGE_PORT_KEY]: raw });
    bridgePort = raw;
    syncBridgePortUi(`${bridgePort} saved — reconnecting`);
  } catch (error) {
    setText("bridgePortStatus", `save failed: ${error}`);
  }
}

const isDetached = new URLSearchParams(window.location.search).get("detached") === "1";
if (isDetached) {
  document.body.classList.add("detached");
  document.title = "IQ Bot Status — Dashboard";
}

let previousFrames = null;
let framesRatePerMinute = null;

async function focusExistingDashboard(windowId) {
  if (!windowId) return false;
  try {
    await chrome.windows.get(windowId);
    await chrome.windows.update(windowId, { focused: true });
    return true;
  } catch {
    return false;
  }
}

async function openDashboardWindow() {
  const stored = await chrome.storage.session.get([
    DASHBOARD_WINDOW_KEY,
    DASHBOARD_BOUNDS_KEY,
  ]);
  const existing = stored[DASHBOARD_WINDOW_KEY];
  if (await focusExistingDashboard(existing)) {
    return;
  }
  const bounds = stored[DASHBOARD_BOUNDS_KEY] || {};
  const createOptions = {
    url: chrome.runtime.getURL("popup.html?detached=1"),
    type: "popup",
    width: Number(bounds.width) || DASHBOARD_DEFAULT_WIDTH,
    height: Number(bounds.height) || DASHBOARD_DEFAULT_HEIGHT,
    focused: true,
  };
  if (Number.isFinite(Number(bounds.left)) && Number.isFinite(Number(bounds.top))) {
    createOptions.left = Number(bounds.left);
    createOptions.top = Number(bounds.top);
  }
  const created = await chrome.windows.create(createOptions);
  if (created && created.id !== undefined) {
    await chrome.storage.session.set({ [DASHBOARD_WINDOW_KEY]: created.id });
  }
}

const detachButton = byId("detachButton");
if (detachButton) {
  if (isDetached) {
    detachButton.classList.add("hidden");
  } else {
    detachButton.addEventListener("click", async () => {
      try {
        await openDashboardWindow();
      } catch (error) {
        detachButton.textContent = "Open failed";
        detachButton.title = String(error);
      }
    });
  }
}

const stopRunnerButton = byId("stopRunnerButton");
if (stopRunnerButton) {
  stopRunnerButton.addEventListener("click", async () => {
    if (!window.confirm("Request graceful stop of the active runner? Open trades will settle before the process exits.")) {
      return;
    }
    setText("stopRunnerStatus", "sending graceful stop request...");
    try {
      const tabs = await chrome.tabs.query({ url: "*://*.iqoption.com/*" });
      let sent = false;
      let lastReason = "no IQ Option tab found";
      for (const tab of tabs) {
        if (typeof tab.id !== "number") continue;
        try {
          const response = await chrome.tabs.sendMessage(tab.id, {
            source: "IQ_POPUP",
            action: "stop_runner",
          });
          if (response && response.ok) {
            sent = true;
            break;
          }
          if (response && response.reason) lastReason = response.reason;
        } catch (error) {
          lastReason = String(error);
        }
      }
      setText(
        "stopRunnerStatus",
        sent ? "stop requested - waiting for settlement and exit" : `stop failed: ${lastReason}`
      );
    } catch (error) {
      setText("stopRunnerStatus", `stop failed: ${String(error)}`);
    }
  });
}

const saveBridgePortButton = byId("saveBridgePort");
if (saveBridgePortButton) {
  saveBridgePortButton.addEventListener("click", async () => {
    await saveBridgePortSetting();
  });
}

function byId(id) {
  return document.getElementById(id);
}

function setText(id, value) {
  const el = byId(id);
  if (!el) return;
  el.textContent = value === null || value === undefined || value === "" ? "—" : String(value);
}

function setClass(el, className) {
  if (el) el.className = className;
}

function money(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  const sign = number > 0 ? "+" : "";
  return `${sign}$${number.toFixed(2)}`;
}

function plainMoney(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return `$${number.toFixed(2)}`;
}

function pnlClass(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || Math.abs(number) < 0.005) return "flat";
  return number > 0 ? "positive" : "negative";
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes > 0) return `${minutes}m ${String(secs).padStart(2, "0")}s`;
  return `${secs}s`;
}

function formatAge(ms) {
  const number = Number(ms);
  if (!Number.isFinite(number)) return "—";
  if (number < 1000) return "just now";
  const seconds = Math.floor(number / 1000);
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s ago`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m ago`;
}

function formatClock(value) {
  if (value === null || value === undefined) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function setPnl(id, value) {
  const el = byId(id);
  if (!el) return;
  el.textContent = money(value);
  el.className = `value pnl ${pnlClass(value)}`;
}

function setHintColored(id, value, tone) {
  const el = byId(id);
  if (!el) return;
  el.textContent = value;
  el.className = `hint ${tone || ""}`.trim();
}

function renderHeader(state, runner) {
  const status = runner && runner.status ? runner.status : null;
  setText("assetName", status ? status.asset : "no runner status");
  setText("activeId", status && status.active_id !== null ? `active_id ${status.active_id}` : "active_id —");
  setText(
    "headerBridgePort",
    bridgePort === null ? "port —" : `port ${bridgePort}`
  );
  const mode = status ? String(status.mode || "unknown").toLowerCase() : "unknown";
  setText("modeBadge", mode.toUpperCase());
  setClass(byId("modeBadge"), `pill mode-${mode}`);
  setText(
    "extVersion",
    `ext ${chrome.runtime.getManifest ? chrome.runtime.getManifest().version : "?"}`
  );
  setText("footerExt", `extension ${chrome.runtime.getManifest ? chrome.runtime.getManifest().version : "?"}`);
}

function renderRunnerCard(state, status, runnerAge) {
  const now = Date.now();
  const pill = byId("runnerIdentityPill");
  const button = byId("stopRunnerButton");
  const bridge = (state && state.bridge) || {};
  const activePort = bridgePort !== null ? bridgePort : (bridge.port || null);
  const stale = Boolean(status) && (!Number.isFinite(runnerAge) || runnerAge > OFFLINE_AFTER_MS);
  if (!status || stale) {
    if (pill) {
      pill.textContent = stale ? "STALE" : "NO RUNNER";
      pill.className = `mini-pill ${stale ? "warn" : ""}`;
    }
    setText("runnerAccount", status && status.account_name ? `${status.account_name} (${status.account_kind || "-"})` : "-");
    setText("runnerPidPort", status && status.pid ? `pid ${status.pid} / port ${status.port || activePort || "-"}` : (activePort ? `no runner on port ${activePort}` : "no port configured"));
    setText("runnerRunId", status && status.run_id ? status.run_id : "-");
    setText("runnerModeSet", status ? `${String(status.mode || "-").toUpperCase()} / ${status.signal_set || "-"}` : "-");
    setText("runnerStakeMode", status && status.stake_mode ? status.stake_mode : "-");
    setText("runnerTimes", stale ? `last heartbeat ${formatAge(runnerAge)}` : "no heartbeat");
    if (button) button.disabled = true;
    if (stale) {
      setText("stopRunnerStatus", "runner heartbeat stale - cannot request stop");
    } else if (bridge.connected === false) {
      setText("stopRunnerStatus", `bridge disconnected${bridge.error ? ` (${bridge.error})` : ""} - no runner listening`);
    } else if (bridge.connected === true) {
      setText("stopRunnerStatus", "bridge connected but no runner heartbeat");
    } else {
      setText("stopRunnerStatus", "no active runner");
    }
    return;
  }
  const stateName = String(status.state || "unknown");
  const runnerStatus = String(status.runner_status || stateName);
  const paused = ["stopped", "stopping"].includes(stateName) || ["stopped", "stopping"].includes(runnerStatus);
  if (pill) {
    pill.textContent = runnerStatus.toUpperCase();
    const good = ["live_trading", "trading", "ready_waiting_event"].includes(stateName);
    const bad = ["halted", "error", "needs_manual_recovery"].includes(stateName);
    pill.className = `mini-pill ${paused ? "warn" : good ? "good" : bad ? "bad" : ""}`;
  }
  setText("runnerAccount", `${status.account_name || "-"} (${status.account_kind || "-"})`);
  setText("runnerPidPort", `pid ${status.pid || "-"} / port ${status.port || activePort || "-"}`);
  setText("runnerRunId", status.run_id || "-");
  setText("runnerModeSet", `${String(status.mode || "-").toUpperCase()} / ${status.signal_set || "-"}`);
  setText("runnerStakeMode", status.stake_mode || "-");
  const started = status.started_at ? formatClock(Number(status.started_at) * 1000) : "-";
  setText("runnerTimes", `started ${started} / heartbeat ${formatAge(runnerAge)}`);
  if (button) button.disabled = paused;
  setText(
    "stopRunnerStatus",
    paused ? "runner stopping or stopped"
      : bridge.connected === false ? "bridge disconnected - stop may be unavailable"
      : "graceful stop stops every runner on this account and waits for open trades to settle"
  );
  renderRunnerRuns(status);
}

function renderRunnerRuns(status) {
  const container = byId("runnerRunsList");
  if (!container) return;
  const runs = status && Array.isArray(status.runner_runs) ? status.runner_runs : [];
  if (runs.length <= 1) {
    const laneSet = status && (status.lane_set_name || status.lane_set);
    container.textContent = laneSet
      ? `Lane set: ${laneSet} (${(status.lanes_selected || []).length} lanes)`
      : "Single runner.";
    return;
  }
  container.replaceChildren();
  const head = document.createElement("div");
  head.className = "small dim";
  const haltSuffix = status.halt_reason ? `: ${status.halt_reason}` : "";
  head.textContent = `${runs.length} runners on this account (${status.port || "-"})${status.halted ? ` - HALTED${haltSuffix}` : ""}`;
  container.append(head);
  for (const run of runs) {
    const row = document.createElement("div");
    row.className = "kv";
    const left = document.createElement("span");
    left.textContent = `${run.account_name || "-"} / ${run.lane_set || "inline"} (${(run.lanes || []).length} lanes)`;
    const right = document.createElement("span");
    const runHalt = run.halted
      ? ` / HALTED${run.halt_reason ? `: ${run.halt_reason}` : ""}`
      : "";
    right.textContent = `${run.status || "-"}${runHalt} pid ${run.pid || "-"}`;
    row.append(left, right);
    container.append(row);
  }
}

function renderCollection(status) {
  const pill = byId("collectionPill");
  const leaderEl = byId("collectionLeader");
  const list = byId("collectorsList");
  const daemonCollection = status && status.daemon_collection ? status.daemon_collection : null;
  const activeCollection = daemonCollection || (status && status.collection ? status.collection : {});
  const collectors = daemonCollection && Array.isArray(daemonCollection.collectors)
    ? daemonCollection.collectors
    : status && Array.isArray(status.collectors) ? status.collectors : [];
  const collection = activeCollection;
  const daemonMode = Boolean(status && status.daemon);
  if (!status) {
    if (pill) {
      pill.textContent = "NO RUNNER";
      pill.className = "mini-pill";
    }
    setText("collectionLeader", "No runner heartbeat.");
    if (list) list.textContent = "No collector lanes active.";
    return;
  }
  const leader = Boolean(collection.leader);
  if (pill) {
    pill.textContent = leader ? "COLLECTING" : "STANDBY";
    pill.className = `mini-pill ${leader ? "good" : "warn"}`;
  }
  if (leaderEl) {
    if (daemonMode) {
      const written = collection.written !== undefined ? collection.written : "-";
      leaderEl.textContent = `Daemon collects all configured catalog assets on port ${collection.port || status.port || "-"} (written=${written}${collection.ticks !== undefined ? ` / ticks=${collection.ticks}` : ""}).`;
    } else {
      leaderEl.textContent = leader
        ? `This runner is the tick-store writer (${collection.account || "-"} / port ${collection.port || "-"}).`
        : `Another runner owns tick-store collection${collection.owner && collection.owner.account ? ` (${collection.owner.account} / port ${collection.owner.port})` : ""}; this runner is standby.`;
    }
  }
  if (!list) return;
  list.replaceChildren();
  if (!collectors.length) {
    const empty = document.createElement("div");
    empty.className = "small dim";
    empty.textContent = "No collect-only lanes configured.";
    list.append(empty);
    return;
  }
  for (const item of collectors) {
    const row = document.createElement("div");
    row.className = "kv";
    const name = document.createElement("span");
    name.textContent = `${item.symbol || "-"} (${item.status || "-"})`;
    const detail = document.createElement("span");
    const age = item.last_tick_age_seconds;
    detail.textContent = `ticks ${Number(item.ticks || 0)} / written ${Number(item.written || 0)}${Number.isFinite(Number(age)) ? ` / last ${formatAge(Number(age) * 1000)}` : ""}`;
    row.append(name, detail);
    list.append(row);
  }
}

function renderOffline(state, runnerStatus, runnerAge) {
  const banner = byId("offlineBanner");
  const offline = !runnerStatus || !Number.isFinite(runnerAge) || runnerAge > OFFLINE_AFTER_MS;
  if (!offline) {
    banner.classList.add("hidden");
    return false;
  }
  banner.classList.remove("hidden");
  if (bridgePort === null) {
    setText(
      "offlineText",
      "No bridge port configured for this Chrome profile."
    );
    setText("stateHeadline", "BRIDGE PORT NOT SET");
    setText(
      "stateDetail",
      "Choose 8766 for live or 8767 for gold demo in Bridge port above, then start runner.py."
    );
    setText("updatedAge", "no bridge port");
    setClass(byId("stateCard"), "card state-card state-offline");
    return true;
  }
  const bridge = (state && state.bridge) || {};
  const activePort = bridge.port || bridgePort;
  const bridgeUrl = `ws://127.0.0.1:${activePort}`;
  if (!runnerStatus) {
    if (bridge.connected === false) {
      setText(
        "offlineText",
        `Bridge disconnected on ${bridgeUrl}${bridge.error ? ` (${bridge.error})` : ""}. No runner is listening on port ${activePort}.`
      );
      setText("stateHeadline", "NO RUNNER LISTENING");
      setText(
        "stateDetail",
        `Start runner.py for port ${activePort} or check the account/port mapping.`
      );
    } else if (bridge.connected === true) {
      setText(
        "offlineText",
        `Bridge connected on ${bridgeUrl}, but no runner heartbeat has arrived.`
      );
      setText("stateHeadline", "BRIDGE CONNECTED / NO RUNNER");
      setText(
        "stateDetail",
        `The extension reached port ${activePort}, but no runner status was received. Check the bound account/runner.`
      );
    } else {
      setText(
        "offlineText",
        `No status received on ${bridgeUrl} yet. Start the runner for port ${activePort}.`
      );
      setText("stateHeadline", "WAITING FOR RUNNER");
      setText(
        "stateDetail",
        `Start runner.py bound to port ${activePort}; this popup updates when the first heartbeat arrives.`
      );
    }
    setText("updatedAge", "no heartbeat");
  } else {
    setText(
      "offlineText",
      `Last heartbeat ${formatAge(runnerAge)} on ${bridgeUrl}.`
    );
    setText("stateHeadline", "RUNNER OFFLINE");
    setText(
      "stateDetail",
      `No heartbeat for ${formatAge(runnerAge)} — check the runner bound to port ${bridgePort}.`
    );
    setText("updatedAge", `last heartbeat ${formatAge(runnerAge)}`);
  }
  setClass(byId("stateCard"), "card state-card state-offline");
  return true;
}

function renderStateCard(status, now, offline) {
  if (offline) return;
  const card = byId("stateCard");
  setClass(card, `card state-card state-${status.state || "offline"}`);
  setText("stateHeadline", status.headline || "—");
  setText("stateDetail", status.detail || "—");
  const age = now - Number(status.updated_at) * 1000;
  setText("updatedAge", `updated ${formatAge(age)}`);
  setText("runId", status.run_id || "");
  setText("footerHeartbeat", `heartbeat ${formatAge(age)}`);
}

function isHaltedStatus(status) {
  return Boolean(status && (status.halted || String(status.state || "") === "halted"));
}

function haltedReasonText(status) {
  const reason = status && status.halt_reason ? String(status.halt_reason) : "halted";
  const scope = status && status.halt_scope ? `${String(status.halt_scope)} ` : "";
  return `${scope}${reason}`.trim();
}

function renderWarmup(status) {
  const warmup = status.warmup || {};
  const halted = isHaltedStatus(status);
  const completed = Number(warmup.completed_candles || 0);
  const required = Number(warmup.required_candles || 8);
  const covered = Number(warmup.covered_candles || 0);
  const requiredCovered = Number(warmup.required_covered_candles || 7);
  const percent = required > 0 ? Math.min(100, (completed / required) * 100) : 0;
  const fill = byId("warmupFill");
  fill.style.width = `${percent}%`;
  setClass(fill, `progress-fill${warmup.market_ready ? " ready" : ""}`);

  setText("warmupText", `Candles ${completed}/${required} · tick-covered ${covered}/${requiredCovered} · forming ${Number(warmup.forming_ticks || 0)} ticks`);
  const eta = Number(warmup.eta_seconds);
  if (warmup.market_ready) {
    setText("warmupEta", halted ? "READY - HALTED" : "READY");
  } else if (Number.isFinite(eta) && eta > 0) {
    setText("warmupEta", `ETA ${formatDuration(eta)}`);
  } else {
    setText("warmupEta", "—");
  }

  const flags = [
    ["checkSnapshot", Boolean(warmup.snapshot_ready), "Snapshot"],
    ["checkProfiles", Boolean(warmup.tick_profiles_ready), "Profiles"],
    [
      "checkMarket",
      Boolean(warmup.market_ready),
      halted ? "Market ready (data only)" : "Market ready",
    ],
  ];
  for (const [id, ready, label] of flags) {
    const el = byId(id);
    el.textContent = `${ready ? "✓" : "•"} ${label}`;
    setClass(el, `check${ready ? " ready" : ""}`);
  }

  const rejection = status.rejection || {};
  const gate = rejection.gate ? String(rejection.gate).replaceAll("_", " ") : "—";
  const reason = rejection.reason || "";
  const gateLine = byId("gateLine");
  if (halted) {
    gateLine.textContent = `Blocking: TRADING HALTED - ${haltedReasonText(status)} (no orders placed)`;
    setClass(gateLine, "gate-line warn");
  } else if (warmup.market_ready) {
    gateLine.textContent = reason ? `Current gate: ${gate} — ${reason}` : `Current gate: ${gate}`;
    setClass(gateLine, "gate-line");
  } else {
    const parts = [gate === "—" ? "warmup" : gate];
    if (reason) parts.push(reason);
    gateLine.textContent = `Blocking: ${parts.join(" — ")}`;
    setClass(gateLine, "gate-line warn");
  }
  if (warmup.last_error) {
    gateLine.textContent += ` · ${warmup.last_error}`;
  }

  const market = status.market || {};
  const marketPill = byId("marketPill");
  if (halted) {
    marketPill.textContent = "entries blocked";
    setClass(marketPill, "mini-pill bad");
  } else if (market.open === false) {
    marketPill.textContent = "market closed";
    setClass(marketPill, "mini-pill warn");
  } else if (market.entry_allowed === false) {
    marketPill.textContent = "pre-close";
    setClass(marketPill, "mini-pill warn");
  } else {
    marketPill.textContent = "market open";
    setClass(marketPill, "mini-pill good");
  }
  const marketBits = [];
  if (market.configured === false) marketBits.push("no schedule configured");
  else {
    marketBits.push(market.open ? "market open" : "market closed");
    marketBits.push(
      halted ? "entries blocked by trading halt" : market.entry_allowed ? "entries allowed" : "entries blocked"
    );
    if (market.entry_buffer_seconds !== undefined) {
      marketBits.push(`buffer ${market.entry_buffer_seconds}s`);
    }
  }
  if (market.block_reason) marketBits.push(`block: ${market.block_reason}`);
  setText("marketLine", scheduleSummary(marketBits, market));
}

function scheduleSummary(bits, market) {
  return bits.join(" · ");
}

function renderSession(status) {
  const session = status.session || {};
  const mode = String(status.mode || "paper").toLowerCase();
  setText("sessionRuntime", formatDuration(session.runtime_seconds));
  setText("sessionTrades", `${Number(session.trades_opened || 0)}`);
  setText("sessionOpen", `${Number(session.open_trades || 0)} open · ${Number(session.settled || 0)} settled`);
  setText("sessionWld", `${Number(session.wins || 0)} / ${Number(session.losses || 0)} / ${Number(session.draws || 0)}`);
  const winRate = session.win_rate;
  setText(
    "sessionWinRate",
    winRate === null || winRate === undefined
      ? "win rate —"
      : `win rate ${(Number(winRate) * 100).toFixed(1)}%`
  );
  setPnl("sessionNet", session.net_pnl);
  setText("sessionStaked", `${plainMoney(session.staked)} staked`);
  setText("sessionBalance", plainMoney(session.current_balance));
  const change = Number(session.balance_change);
  const changeEl = byId("sessionBalanceChange");
  if (session.starting_balance === null || session.starting_balance === undefined) {
    changeEl.textContent = "start balance —";
    changeEl.className = "hint";
  } else {
    changeEl.textContent = `start ${plainMoney(session.starting_balance)} (${money(change)})`;
    changeEl.className = `hint ${change > 0 ? "good-text" : change < 0 ? "bad-text" : ""}`;
  }
  setText("sessionStreak", `${Number(session.losing_streak || 0)} / max ${Number(session.max_losing_streak || 0)}`);
  setText("sessionSettled", `${Number(session.settled || 0)} settled`);
  setText("sessionStake", status.stake !== null && status.stake !== undefined ? `${plainMoney(status.stake)} fixed` : "—");
  setText("sessionSignals", `${Number(session.signals || 0)} signals · ${Number(session.ticks || 0)} ticks`);

  const last = session.last_trade;
  const lastEl = byId("sessionLastTrade");
  if (!last) {
    lastEl.textContent = "No trade yet this session.";
  } else if (last.outcome === "open") {
    lastEl.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = `OPEN ${String(last.direction || "").toUpperCase()}`;
    lastEl.append(strong, ` · ${plainMoney(last.stake)} @ ${last.payout ?? "—"}% · ${formatClock(Number(last.at) * 1000)}`);
  } else {
    lastEl.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = `${String(last.outcome || "settled").toUpperCase()} ${String(last.direction || "").toUpperCase()}`;
    const tone = last.outcome === "win" ? "good-text" : last.outcome === "loss" ? "bad-text" : "";
    strong.className = tone;
    lastEl.append(
      strong,
      ` · ${money(last.profit)} · ${plainMoney(last.stake)} stake · ${formatClock(Number(last.at) * 1000)}`
    );
  }
  if (mode === "paper") {
    setText("sessionStake", status.stake !== null && status.stake !== undefined ? `${plainMoney(status.stake)} paper` : "paper");
  }
}

function renderDay(status) {
  const day = status.live_day;
  if (!day) {
    byId("dayEmpty").classList.remove("hidden");
    byId("dayBody").classList.add("hidden");
    setText("dayDate", "—");
    return;
  }
  byId("dayEmpty").classList.add("hidden");
  byId("dayBody").classList.remove("hidden");
  setText("dayDate", day.day || "UTC day");
  setText("dayTrades", `${Number(day.trades || 0)}`);
  setText("dayWld", `${Number(day.wins || 0)}W / ${Number(day.losses || 0)}L / ${Number(day.draws || 0)}D`);
  setPnl("dayNet", day.net_pnl);
  setText("dayStake", `stake ${plainMoney(day.stake)}`);
}

function renderOpenTrade(status, now) {
  const trade = status.open_trade;
  const body = byId("openTradeBody");
  const empty = byId("openTradeEmpty");
  if (!trade) {
    body.classList.add("hidden");
    body.replaceChildren();
    empty.classList.remove("hidden");
    setText("openTradeStatus", "flat");
    return;
  }
  empty.classList.add("hidden");
  body.classList.remove("hidden");
  body.replaceChildren();
  const expiry = Number(trade.expiry_time);
  const remaining = Number.isFinite(expiry) ? Math.max(0, Math.ceil(expiry - now / 1000)) : null;
  setText("openTradeStatus", remaining !== null ? `expires in ${remaining}s` : "open");
  const rows = [
    ["Direction", String(trade.direction || "—").toUpperCase(), `value direction-${String(trade.direction || "").toLowerCase()}`],
    ["Stake / payout", `${plainMoney(trade.stake)} @ ${trade.payout ?? "—"}%`, "value"],
    ["Entry", trade.entry_price !== null && trade.entry_price !== undefined ? Number(trade.entry_price).toFixed(2) : "—", "value"],
    ["Option ID", trade.option_id ?? "—", "value small-value"],
  ];
  for (const [label, value, cls] of rows) {
    const row = document.createElement("div");
    row.className = "trade-row";
    const labelEl = document.createElement("div");
    labelEl.className = "label";
    labelEl.textContent = label;
    const valueEl = document.createElement("div");
    valueEl.className = cls;
    valueEl.textContent = String(value);
    row.append(labelEl, valueEl);
    body.append(row);
  }
}

function renderFeed(status, state, now) {
  const page = state.page || null;
  const health = state.health || null;
  const bridge = state.bridge || null;
  const extension = status.extension || {};
  const lane = status.lane || {};
  const feed = lane.feed || {};

  if (page) {
    const socket = String(page.socket || "unknown");
    const socketEl = byId("pageSocket");
    socketEl.textContent = socket;
    socketEl.className = `health-value ${socket === "OPEN" ? "good-text" : "bad-text"}`;
    const ageMs = Number(page.last_message_age_ms || 0) + Math.max(0, now - Number(page.received_at || now));
    setText("pageMsgAge", `last msg ${formatAge(ageMs)}`);
    const statusAge = now - Number(page.received_at || 0);
    setText("pageStatusAge", `page report ${formatAge(statusAge)}`);
    if (statusAge > PAGE_SAMPLE_STALE_MS) {
      setHintColored("pageStatusAge", `stale page report ${formatAge(statusAge)}`, "warn-text");
    }
    setText("pageVisibility", page.visibility || "unknown");
    const visEl = byId("pageVisibility");
    visEl.className = `health-value ${page.visibility === "visible" ? "good-text" : "warn-text"}`;
  } else {
    setText("pageSocket", "no report");
    setClass(byId("pageSocket"), "health-value warn-text");
    setText("pageMsgAge", "refresh page with ext 1.2");
    setText("pageVisibility", "—");
    setText("pageStatusAge", "—");
  }

  const bridgeConnected = Boolean(
    (bridge && bridge.connected) ||
      (health && health.bridge_connected) ||
      extension.bridge_connected
  );
  const bridgeEl = byId("bridgeState");
  bridgeEl.textContent = bridgeConnected ? "CONNECTED" : "DISCONNECTED";
  bridgeEl.className = `health-value ${bridgeConnected ? "good-text" : "bad-text"}`;
  setText(
    "bridgeClients",
    bridgePort === null
      ? "ws not configured"
      : `${Number(extension.clients || 0)} tab client(s) · ws ${bridgePort}`
  );

  if (health && Number.isFinite(Number(health.frames_forwarded))) {
    const frames = Number(health.frames_forwarded);
    const at = Number(health.received_at || now);
    if (previousFrames && at > previousFrames.at) {
      const deltaFrames = frames - previousFrames.frames;
      if (deltaFrames >= 0) {
        framesRatePerMinute = (deltaFrames / (at - previousFrames.at)) * 60000;
      }
    }
    previousFrames = { frames, at };
    setText(
      "framesForwarded",
      framesRatePerMinute === null ? `${frames}` : `${frames} (${Math.round(framesRatePerMinute)}/min)`
    );
    const lastFrame = Number(health.last_frame_at);
    setText(
      "captureAge",
      Number.isFinite(lastFrame) && lastFrame > 0 ? `last frame ${formatAge(now - lastFrame)}` : "no frames yet"
    );
  } else {
    setText("framesForwarded", "—");
    setText("captureAge", "—");
  }
  const captureAge = Number(extension.last_capture_age_seconds);
  if (Number.isFinite(captureAge)) {
    const current = Math.max(0, captureAge * 1000 + 5000);
    setHintColored("captureAge", `runner capture ${formatAge(current)}`, captureAge > 10 ? "warn-text" : "");
  }

  const ticks = lane.ticks !== undefined ? lane.ticks : status.counts ? status.counts.ticks : 0;
  setText("tickCount", `${Number(ticks || 0)}`);
  const tickAge = Number(lane.tick_age_seconds);
  setHintColored(
    "tickAge",
    Number.isFinite(tickAge) ? `last tick ${tickAge.toFixed(1)}s ago` : "no ticks yet",
    Number.isFinite(tickAge) && tickAge > 10 ? "warn-text" : ""
  );
  const ids = lane.active_ids || {};
  const idEntries = Object.entries(ids).sort((a, b) => Number(b[1]) - Number(a[1]));
  setText(
    "activeIds",
    idEntries.length ? idEntries.slice(0, 4).map(([id, count]) => `${id}: ${count}`).join(", ") : "none yet"
  );
  const accepted = feed.accepted !== undefined ? feed.accepted : feed.bridge_received;
  setText(
    "feedCounts",
    `accepted ${accepted ?? "—"} · stale ${feed.bridge_stale ?? 0} · malformed ${feed.bridge_malformed ?? 0}`
  );

  const feedState = lane.feed_state || "unknown";
  const feedPill = byId("feedStatePill");
  feedPill.textContent = feedState.replaceAll("_", " ");
  setClass(
    feedPill,
    `title-sub ${feedState === "running" ? "good-text" : feedState === "needs_manual_recovery" ? "bad-text" : "warn-text"}`
  );
}

function renderRecovery(status) {
  const lane = status.lane || {};
  setText("recoveryFeedState", String(lane.feed_state || "—").replaceAll("_", " "));
  setText("reloadAttempts", `${Number(lane.reload_attempts || 0)}`);
  let ackText = "none";
  let tone = "";
  if (lane.reload_pending) {
    ackText = "requested — waiting for ack";
    tone = "warn";
  } else if (lane.last_reload_ack_ok === true) {
    ackText = `acknowledged ${formatClock(Number(lane.last_reload_ack_at) * 1000)}`;
    tone = "ok";
  } else if (lane.last_reload_ack_ok === false) {
    ackText = lane.last_reload_error || "not acknowledged";
    tone = "bad";
  }
  setText("reloadAck", ackText);
  const ackEl = byId("reloadAck");
  ackEl.className = tone === "bad" ? "bad-text" : tone === "warn" ? "warn-text" : tone === "ok" ? "good-text" : "";

  const market = status.market || {};
  const halted = isHaltedStatus(status);
  const scheduleBits = [];
  scheduleBits.push(market.configured === false ? "not configured" : market.open ? "open" : "closed");
  scheduleBits.push(
    halted ? "entries blocked by trading halt" : market.entry_allowed === false ? "entries blocked" : "entries allowed"
  );
  if (market.block_reason) scheduleBits.push(market.block_reason);
  setText("scheduleText", scheduleBits.join(" · "));

  const pill = byId("recoveryPill");
  const manual = byId("manualRecovery");
  if (lane.needs_manual_recovery) {
    pill.textContent = "manual recovery";
    pill.className = "mini-pill bad";
    manual.classList.remove("hidden");
  } else if (lane.feed_state === "waiting_for_feed") {
    pill.textContent = "waiting";
    pill.className = "mini-pill warn";
    manual.classList.add("hidden");
  } else if (lane.last_reload_ack_ok === false && lane.reload_attempts > 0) {
    pill.textContent = "reload unacked";
    pill.className = "mini-pill bad";
    manual.classList.add("hidden");
  } else {
    pill.textContent = "ok";
    pill.className = "mini-pill good";
    manual.classList.add("hidden");
  }
}

function formatEventFields(fields) {
  const pairs = [];
  for (const [key, value] of Object.entries(fields)) {
    if (value === null || value === undefined || value === "") continue;
    if (typeof value === "number") {
      pairs.push(`${key}=${Number.isInteger(value) ? value : value.toFixed(2)}`);
    } else {
      pairs.push(`${key}=${value}`);
    }
  }
  return pairs.join(" ");
}

function renderEvents(status) {
  const container = byId("eventsList");
  container.replaceChildren();
  const events = Array.isArray(status.events) ? status.events : [];
  if (!events.length) {
    const empty = document.createElement("div");
    empty.className = "event empty";
    empty.textContent = "No events yet.";
    container.append(empty);
    return;
  }
  const halted = isHaltedStatus(status);
  const recent = [...events].reverse().slice(0, 10);
  for (const event of recent) {
    const row = document.createElement("div");
    const eventKind = String(event.kind || "event");
    row.className = ["trading_halted", "halt", "halt_cleared"].includes(eventKind)
      ? "event event-halt"
      : "event";
    const time = document.createElement("span");
    time.className = "event-time";
    time.textContent = formatClock(event.t);
    const kind = document.createElement("span");
    kind.className = "event-kind";
    let kindLabel = eventKind.replaceAll("_", " ");
    if (halted && eventKind === "market_ready") {
      kindLabel = "market ready (data only)";
    }
    kind.textContent = kindLabel;
    const fields = document.createElement("span");
    fields.className = "event-fields";
    const rest = { ...event };
    delete rest.t;
    delete rest.kind;
    fields.textContent = formatEventFields(rest);
    row.append(time, kind, fields);
    container.append(row);
  }
}

function daemonCollectionStatus(daemon, now) {
  if (!daemon) return null;
  const age = now - Number(daemon.received_at || 0);
  if (!Number.isFinite(age) || age > DAEMON_OFFLINE_AFTER_MS) return null;
  const collection = daemon.collection || (daemon.daemon && daemon.daemon.collection) || null;
  if (!collection) return null;
  return {
    daemon: true,
    status: "daemon",
    port: collection.port || (daemon.daemon && daemon.daemon.port) || null,
    daemon_collection: collection,
  };
}

function render(state) {
  const now = Date.now();
  const runner = state && state.runner ? state.runner : null;
  const runnerStatus = runner && runner.status ? runner.status : null;
  const runnerAge = runner ? now - Number(runner.received_at || 0) : Number.POSITIVE_INFINITY;
  const daemon = state && state.daemon ? state.daemon : null;
  renderHeader(state, runner);
  renderRunnerCard(state, runnerStatus, runnerAge);
  const collectionFresh = runnerStatus && Number.isFinite(runnerAge) && runnerAge <= OFFLINE_AFTER_MS;
  const collectionStatus = collectionFresh
    ? runnerStatus
    : daemonCollectionStatus(daemon, now);
  renderCollection(collectionStatus);
  const offline = renderOffline(state, runnerStatus, runnerAge);
  if (offline) {
    setText("recoveryFeedState", "offline");
    return;
  }
  renderStateCard(runnerStatus, now, false);
  renderWarmup(runnerStatus);
  renderSession(runnerStatus);
  renderDay(runnerStatus);
  renderOpenTrade(runnerStatus, now);
  renderFeed(runnerStatus, state, now);
  renderRecovery(runnerStatus);
  renderEvents(runnerStatus);
  setText("footerHeartbeat", `heartbeat ${formatAge(runnerAge)}`);
}

async function refresh() {
  try {
    const got = await chrome.storage.session.get(STORAGE_KEY);
    render(got[STORAGE_KEY] || {});
  } catch (error) {
    render({});
  }
}

async function initBridgePort() {
  await loadBridgePortSetting();
  if (chrome.storage && chrome.storage.onChanged) {
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== "local" || !changes[BRIDGE_PORT_KEY]) {
        return;
      }
      bridgePort = parseBridgePort(changes[BRIDGE_PORT_KEY].newValue);
      syncBridgePortUi();
    });
  }
}

initBridgePort();
refresh();
setInterval(refresh, 1000);
