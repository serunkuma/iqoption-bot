(() => {
  const NativeWebSocket = window.WebSocket;
  const ORIGIN = window.location.origin;
  let activeSocket = null;
  let lastMessageAt = 0;

  const post = (message) => {
    try {
      window.postMessage(message, ORIGIN);
    } catch {
      // Ignore postMessage failures; capture must never break the page.
    }
  };

  const socketState = () => {
    if (!activeSocket) {
      return "none";
    }
    switch (activeSocket.readyState) {
      case 0:
        return "CONNECTING";
      case 1:
        return "OPEN";
      case 2:
        return "CLOSING";
      case 3:
        return "CLOSED";
      default:
        return "UNKNOWN";
    }
  };

  const postStatus = () => {
    post({
      source: "IQ_STATUS",
      t: Date.now(),
      socket: socketState(),
      last_message_age_ms: lastMessageAt ? Date.now() - lastMessageAt : null,
      visibility: document.visibilityState,
    });
  };
  setInterval(postStatus, 15000);

  // -- chart panning ------------------------------------------------------
  // Synthetic input is not trusted. Some chart implementations ignore it; the
  // ack tells the tool whether an event was dispatched, not whether it worked.

  function largestCanvas() {
    const canvases = Array.from(document.querySelectorAll("canvas"));
    if (canvases.length === 0) {
      return null;
    }
    canvases.sort(
      (a, b) => b.width * b.height - a.width * a.height
    );
    return canvases[0];
  }

  function panWithWheel(canvas, x, y, pixels) {
    canvas.dispatchEvent(
      new WheelEvent("wheel", {
        bubbles: true,
        cancelable: true,
        clientX: x,
        clientY: y,
        deltaX: -pixels,
        deltaY: 0,
        deltaMode: 0,
      })
    );
  }

  function panWithDrag(canvas, x, y, pixels) {
    const startX = x + pixels / 2;
    const base = {
      bubbles: true,
      cancelable: true,
      clientY: y,
      pointerId: 1,
      pointerType: "mouse",
      isPrimary: true,
      button: 0,
    };
    canvas.dispatchEvent(
      new PointerEvent("pointerdown", { ...base, clientX: startX, buttons: 1 })
    );
    const steps = 6;
    for (let step = 1; step <= steps; step += 1) {
      canvas.dispatchEvent(
        new PointerEvent("pointermove", {
          ...base,
          clientX: startX - (pixels * step) / steps,
          buttons: 1,
        })
      );
    }
    canvas.dispatchEvent(
      new PointerEvent("pointerup", {
        ...base,
        clientX: startX - pixels,
        buttons: 0,
      })
    );
  }

  function pan(method, pixels) {
    const canvas = largestCanvas();
    if (!canvas) {
      return false;
    }
    const rect = canvas.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) {
      return false;
    }
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    if (method === "drag") {
      panWithDrag(canvas, x, y, pixels);
    } else {
      panWithWheel(canvas, x, y, pixels);
    }
    return true;
  }

  window.addEventListener("message", (event) => {
    if (event.source !== window) {
      return;
    }
    const data = event.data;
    if (!data || data.source !== "IQ_COMMAND") {
      return;
    }
    if (data.action === "pan") {
      const pixels = Number(data.pixels) || 400;
      const ok = pan(data.method || "wheel", pixels);
      post({ source: "IQ_ACK", action: "pan", ok, id: data.id });
      return;
    }
    if (data.action === "send" && data.frame) {
      const open = Boolean(activeSocket && activeSocket.readyState === 1);
      if (open) {
        try {
          activeSocket.send(JSON.stringify(data.frame));
        } catch (error) {
          post({ source: "IQ_ACK", action: "send", ok: false, id: data.id });
          return;
        }
      }
      post({ source: "IQ_ACK", action: "send", ok: open, id: data.id });
    }
  });

  // -- websocket interception --------------------------------------------

  class InterceptedWebSocket extends NativeWebSocket {
    constructor(...args) {
      super(...args);
      activeSocket = this;

      this.addEventListener("open", () => {
        lastMessageAt = Date.now();
        postStatus();
      });

      this.addEventListener("close", () => {
        if (activeSocket === this) {
          postStatus();
        }
      });

      this.addEventListener("message", (event) => {
        if (typeof event.data !== "string") {
          return;
        }
        lastMessageAt = Date.now();

        // Reverse-engineering capture: every inbound frame. Tick subscriptions
        // are built from this stream; there is no second socket.
        post({
          source: "IQ_CAPTURE",
          direction: "in",
          t: Date.now(),
          payload: event.data,
        });
      });
      postStatus();
    }

    send(data) {
      if (typeof data === "string") {
        post({
          source: "IQ_CAPTURE",
          direction: "out",
          t: Date.now(),
          payload: data,
        });
      }
      return super.send(data);
    }
  }

  window.WebSocket = InterceptedWebSocket;
})();
