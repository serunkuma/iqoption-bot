const CAPTURE_URL = "ws://localhost:8766";
const RECONNECT_DELAY_MS = 2000;
const MAX_QUEUED_CAPTURE = 2000;

class Forwarder {
  constructor(url, label, maxQueue, onMessage) {
    this.url = url;
    this.label = label;
    this.maxQueue = maxQueue;
    this.onMessage = onMessage;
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
      };

      this.socket.onmessage = (event) => {
        if (this.onMessage) {
          this.onMessage(event.data);
        }
      };

      this.socket.onclose = () => {
        this.socket = null;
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
  if (command?.source !== "IQ_COMMAND") {
    return;
  }
  if (command.action === "reload_tab") {
    chrome.runtime.sendMessage(
      { source: "IQ_CONTENT", action: "reload_tab" },
      (response) => {
        captureForwarder.send(
          JSON.stringify({
            source: "IQ_ACK",
            action: "reload_tab",
            ok: Boolean(response && response.ok),
            id: command.id,
          })
        );
      }
    );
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
  }
});
