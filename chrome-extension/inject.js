(() => {
  const NativeWebSocket = window.WebSocket;
  const ORIGIN = window.location.origin;

  const post = (message) => {
    try {
      window.postMessage(message, ORIGIN);
    } catch {
      // Ignore postMessage failures; capture must never break the page.
    }
  };

  class InterceptedWebSocket extends NativeWebSocket {
    constructor(...args) {
      super(...args);

      this.addEventListener("message", (event) => {
        if (typeof event.data !== "string") {
          return;
        }

        // Reverse-engineering capture: every inbound frame, both directions.
        post({
          source: "IQ_CAPTURE",
          direction: "in",
          t: Date.now(),
          payload: event.data,
        });

        // Existing tick bridge: unchanged behaviour, candle frames only.
        try {
          const payload = JSON.parse(event.data);
          if (payload?.name !== "candle-generated") {
            return;
          }
          post({ source: "IQ_TICK_BRIDGE", payload: event.data });
        } catch {
          // Ignore non-JSON WebSocket messages.
        }
      });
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
