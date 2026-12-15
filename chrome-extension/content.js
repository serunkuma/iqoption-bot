const CAPTURE_URL = "ws://localhost:8766";
const RECONNECT_DELAY_MS = 2000;
const MAX_QUEUED_CAPTURE = 2000;
const HEALTH_REPORT_MS = 3000;

let framesForwarded = 0;
let lastFrameAt = 0;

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
    this.socket = null;
    this.timer = null;
    this.queue = [];
    this.connect();
  }

  connect() {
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
        while (
          this.queue.length > 0 &&
          this.socket.readyState === WebSocket.OPEN
        ) {
          this.socket.send(this.queue.shift());
        }
        if (this.onStateChange) {
          this.onStateChange(true);
        }
      };

      this.socket.onmessage = (event) => {
        if (this.onMessage) {
          this.onMessage(event.data);
        }
      };

      this.socket.onclose = () => {
        this.socket = null;
        if (this.onStateChange) {
          this.onStateChange(false);
        }
        this.scheduleReconnect();
      };

      this.socket.onerror = () => {
        this.socket.close();
      };
    } catch (error) {
      console.error(`[Tick Bridge] ${this.label} could not connect.`, error);
      this.socket = null;
      this.scheduleReconnect();
    }
  }

  scheduleReconnect() {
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
      bridge_connected:
        captureForwarder.socket?.readyState === WebSocket.OPEN,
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
          captureForwarder.send(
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
      captureForwarder.send(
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

const captureForwarder = new Forwarder(
  CAPTURE_URL,
  "frame capture",
  MAX_QUEUED_CAPTURE,
  relayCommand
);

captureForwarder.onStateChange = (connected) => {
  sendToBackground({ action: "bridge_state", connected });
};

function reportHealth() {
  sendToBackground({
    action: "content_health",
    bridge_connected:
      captureForwarder.socket?.readyState === WebSocket.OPEN,
    frames_forwarded: framesForwarded,
    last_frame_at: lastFrameAt,
  });
}

setInterval(reportHealth, HEALTH_REPORT_MS);
reportHealth();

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
    captureForwarder.send(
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
    captureForwarder.send(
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
    captureForwarder.send(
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
