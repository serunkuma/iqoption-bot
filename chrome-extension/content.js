const BRIDGE_PORT_STORAGE_KEY = "iqBridgePort";
const RECONNECT_DELAY_MS = 2000;
const MAX_QUEUED_CAPTURE = 2000;
const HEALTH_REPORT_MS = 3000;

let framesForwarded = 0;
let lastFrameAt = 0;
let captureForwarder = null;
let bridgePort = null;
const pendingFrames = [];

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

function bridgeUrlForPort(port) {
  return port === null ? null : `ws://127.0.0.1:${port}`;
}

function bridgeConnected() {
  return Boolean(
    captureForwarder &&
      captureForwarder.socket &&
      captureForwarder.socket.readyState === WebSocket.OPEN
  );
}

function sendCapture(text) {
  if (captureForwarder) {
    captureForwarder.send(text);
    return;
  }
  if (pendingFrames.length >= MAX_QUEUED_CAPTURE) {
    pendingFrames.shift();
  }
  pendingFrames.push(text);
}

function sendToBackground(message) {
  try {
    chrome.runtime.sendMessage(
      { source: "IQ_CONTENT", ...message },
      () => {
        void chrome.runtime.lastError;
      }
    );
  } catch {
    // Extension context can be invalidated by an extension reload.
  }
}

class Forwarder {
  constructor(url, label, maxQueue, onMessage) {
    this.url = url;
    this.label = label;
    this.maxQueue = maxQueue;
    this.onMessage = onMessage;
    this.onStateChange = null;
    this.lastError = null;
    this.lastErrorAt = 0;
    this.lastConnectedAt = 0;
    this.socket = null;
    this.timer = null;
    this.queue = [];
    this.stopped = false;
    this.connect();
  }

  connect() {
    if (this.stopped) {
      return;
    }
    if (
      this.socket &&
      (this.socket.readyState === WebSocket.CONNECTING ||
        this.socket.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    try {
      this.socket = new WebSocket(this.url);

      this.socket.onopen = () => {
        console.info(`[Tick Bridge] ${this.label} connected to ${this.url}.`);
        this.lastError = null;
        this.lastConnectedAt = Date.now();
        while (
          this.queue.length > 0 &&
          this.socket.readyState === WebSocket.OPEN
        ) {
          this.socket.send(this.queue.shift());
        }
        if (this.onStateChange) {
          this.onStateChange(true, null);
        }
      };

      this.socket.onmessage = (event) => {
        if (this.onMessage) {
          this.onMessage(event.data);
        }
      };

      this.socket.onclose = () => {
        this.socket = null;
        const reason = this.lastError || "bridge_disconnected";
        if (this.onStateChange) {
          this.onStateChange(false, reason);
        }
        this.scheduleReconnect();
      };

      this.socket.onerror = () => {
        this.lastError = "connection_refused_or_closed";
        this.lastErrorAt = Date.now();
        if (this.socket) {
          this.socket.close();
        }
      };
    } catch (error) {
      console.error(`[Tick Bridge] ${this.label} could not connect.`, error);
      this.lastError = String(error || "connection_error");
      this.lastErrorAt = Date.now();
      this.socket = null;
      this.scheduleReconnect();
    }
  }

  scheduleReconnect() {
    if (this.stopped) {
      return;
    }
    if (this.timer === null) {
      this.timer = setTimeout(() => {
        this.timer = null;
        this.connect();
      }, RECONNECT_DELAY_MS);
    }
  }

  send(text) {
    if (this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(text);
      return;
    }

    if (this.queue.length === this.maxQueue) {
      this.queue.shift();
      console.warn(`[Tick Bridge] ${this.label} queue full; dropped oldest.`);
    }
    this.queue.push(text);
  }

  close() {
    this.stopped = true;
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    const socket = this.socket;
    this.socket = null;
    this.onStateChange = null;
    if (socket) {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onclose = null;
      socket.onerror = null;
      try {
        socket.close();
      } catch {
        // Already closed.
      }
    }
  }
}

// Popup actions over the same bridge socket (for example graceful stop).
if (chrome.runtime && chrome.runtime.onMessage) {
  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || message.source !== "IQ_POPUP") {
      return;
    }
    if (message.action === "stop_runner") {
      if (!bridgeConnected()) {
        sendResponse({ ok: false, reason: "bridge_not_connected" });
        return;
      }
      try {
        captureForwarder.socket.send(
          JSON.stringify({ source: "IQ_CONTROL", action: "stop" })
        );
        sendResponse({ ok: true });
      } catch (error) {
        sendResponse({ ok: false, reason: String(error) });
      }
    }
  });
}

// Commands arrive from the Python tool and are relayed into the page.
function relayCommand(text) {
  let command;
  try {
    command = JSON.parse(text);
  } catch {
    return;
  }
  if (!command || typeof command !== "object") {
    return;
  }
  if (command.source === "IQ_SYSTEM_STATUS") {
    sendToBackground({
      action: "system_status",
      status: command.status || null,
      bridge_connected: bridgeConnected(),
      bridge_configured: bridgePort !== null,
      bridge_port: bridgePort,
      bridge_url: bridgeUrlForPort(bridgePort),
      frames_forwarded: framesForwarded,
      last_frame_at: lastFrameAt,
    });
    return;
  }
  if (command.source !== "IQ_COMMAND") {
    return;
  }
  if (command.action === "reload_tab") {
    try {
      chrome.runtime.sendMessage(
        { source: "IQ_CONTENT", action: "reload_tab" },
        (response) => {
          const ok = Boolean(response && response.ok);
          void chrome.runtime.lastError;
          sendCapture(
            JSON.stringify({
              source: "IQ_ACK",
              action: "reload_tab",
              ok,
              id: command.id,
            })
          );
        }
      );
    } catch (error) {
      sendCapture(
        JSON.stringify({
          source: "IQ_ACK",
          action: "reload_tab",
          ok: false,
          id: command.id,
          reason: String(error),
        })
      );
    }
    return;
  }
  window.postMessage(
    {
      source: "IQ_COMMAND",
      action: command.action,
      method: command.method,
      pixels: command.pixels,
      frame: command.frame,
      id: command.id,
    },
    window.location.origin
  );
}

function startForwarder(port) {
  const normalized = parseBridgePort(port);
  if (normalized === null) {
    if (captureForwarder) {
      captureForwarder.close();
      captureForwarder = null;
    }
    bridgePort = null;
    sendToBackground({
      action: "bridge_state",
      connected: false,
      bridge_configured: false,
      bridge_port: null,
      bridge_url: null,
      error: "no_port",
    });
    reportHealth();
    return;
  }
  const url = bridgeUrlForPort(normalized);
  if (captureForwarder && captureForwarder.url === url) {
    bridgePort = normalized;
    return;
  }
  if (captureForwarder) {
    captureForwarder.close();
  }
  bridgePort = normalized;
  const forwarder = new Forwarder(
    url,
    `frame capture :${normalized}`,
    MAX_QUEUED_CAPTURE,
    relayCommand
  );
  captureForwarder = forwarder;
  while (pendingFrames.length > 0) {
    forwarder.send(pendingFrames.shift());
  }
  forwarder.onStateChange = (connected, error) => {
    sendToBackground({
      action: "bridge_state",
      connected,
      bridge_configured: true,
      bridge_port: normalized,
      bridge_url: url,
      error: error || null,
      last_connected_at: forwarder.lastConnectedAt || null,
    });
  };
  reportHealth();
}

function reportHealth() {
  sendToBackground({
    action: "content_health",
    bridge_connected: bridgeConnected(),
    bridge_configured: bridgePort !== null,
    bridge_port: bridgePort,
    bridge_url: bridgeUrlForPort(bridgePort),
    frames_forwarded: framesForwarded,
    last_frame_at: lastFrameAt,
    bridge_error: captureForwarder ? captureForwarder.lastError : null,
    last_connected_at: captureForwarder ? captureForwarder.lastConnectedAt || null : null,
  });
}

async function initBridge() {
  let port = null;
  try {
    const got = await chrome.storage.local.get(BRIDGE_PORT_STORAGE_KEY);
    port = parseBridgePort(got[BRIDGE_PORT_STORAGE_KEY]);
  } catch {
    port = null;
  }
  startForwarder(port);
  if (chrome.storage && chrome.storage.onChanged) {
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== "local" || !changes[BRIDGE_PORT_STORAGE_KEY]) {
        return;
      }
      startForwarder(
        parseBridgePort(changes[BRIDGE_PORT_STORAGE_KEY].newValue)
      );
    });
  }
}

setInterval(reportHealth, HEALTH_REPORT_MS);
reportHealth();
initBridge();

window.addEventListener("message", (event) => {
  if (event.source !== window || event.origin !== window.location.origin) {
    return;
  }

  const data = event.data;

  if (
    data?.source === "IQ_CAPTURE" &&
    typeof data.payload === "string" &&
    (data.direction === "in" || data.direction === "out")
  ) {
    framesForwarded += 1;
    lastFrameAt = Date.now();
    sendCapture(
      JSON.stringify({
        source: "IQ_CAPTURE",
        direction: data.direction,
        t: data.t,
        payload: data.payload,
      })
    );
    return;
  }

  if (data?.source === "IQ_ACK") {
    sendCapture(
      JSON.stringify({
        source: "IQ_ACK",
        action: data.action,
        ok: data.ok,
        id: data.id,
      })
    );
    return;
  }

  if (data?.source === "IQ_STATUS") {
    sendCapture(
      JSON.stringify({
        source: "IQ_STATUS",
        t: data.t,
        socket: data.socket,
        last_message_age_ms: data.last_message_age_ms,
        visibility: data.visibility,
      })
    );
    sendToBackground({
      action: "page_status",
      t: data.t,
      socket: data.socket,
      last_message_age_ms: data.last_message_age_ms,
      visibility: data.visibility,
    });
  }
});
