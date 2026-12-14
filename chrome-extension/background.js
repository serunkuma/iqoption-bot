// Minimal recovery worker: reloads only the IQ Option tab that asked for it.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.source !== "IQ_CONTENT") {
    return;
  }
  if (message.action !== "reload_tab") {
    return;
  }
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
});
