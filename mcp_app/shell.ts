import { App } from "@modelcontextprotocol/ext-apps";

const BOOTH_ORIGIN = "http://127.0.0.1:8765";
const ALLOWED_ORIGINS = new Set<string>([
  "http://127.0.0.1:8765",
  "http://localhost:8765",
]);

const frame = document.getElementById("booth-frame") as HTMLIFrameElement | null;
const overlay = document.getElementById("offline-overlay") as HTMLElement | null;
const statusEl = document.getElementById("offline-status") as HTMLElement | null;
const retryBtn = document.getElementById("retry-btn") as HTMLButtonElement | null;

let canSendMessage = false;
let canUpdateContext = false;
let canCallServerTools = false;
let currentSlide = "";
let boothReady = false;

function postToBooth(payload: Record<string, unknown>): void {
  if (!frame?.contentWindow) return;
  try {
    frame.contentWindow.postMessage(payload, BOOTH_ORIGIN);
  } catch {
    // Frame may still be loading.
  }
}

function sendBridgeReady(): void {
  postToBooth({
    type: "paperbooth:bridge_ready",
    canSendMessage,
    canUpdateContext,
  });
}

function setOffline(visible: boolean, msg?: string): void {
  if (overlay) overlay.hidden = !visible;
  if (statusEl && msg) statusEl.textContent = msg;
}

function loadBoothFrame(forceReload = false): void {
  if (!frame) return;
  const targetUrl = currentSlide
    ? `${BOOTH_ORIGIN}/#slide=${encodeURIComponent(currentSlide)}`
    : `${BOOTH_ORIGIN}/`;
  if (forceReload) {
    boothReady = false;
    frame.src = `${BOOTH_ORIGIN}/?t=${Date.now()}${currentSlide ? `#slide=${encodeURIComponent(currentSlide)}` : ""}`;
    return;
  }
  if (frame.src !== targetUrl) {
    frame.src = targetUrl;
  } else if (currentSlide) {
    postToBooth({ type: "paperbooth:goto", slide: currentSlide });
  }
}

async function checkBoothAndLoad(slide?: string, forceReload = false): Promise<void> {
  if (slide) currentSlide = slide;
  try {
    const res = await fetch(`${BOOTH_ORIGIN}/api/deck`, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    setOffline(false);
    loadBoothFrame(forceReload);
  } catch {
    if (boothReady && !forceReload) {
      setOffline(false);
      if (currentSlide) {
        postToBooth({ type: "paperbooth:goto", slide: currentSlide });
      }
      return;
    }
    setOffline(
      true,
      "Paper Booth server on 127.0.0.1:8765 is starting up or offline. Click Retry in a second.",
    );
  }
}

const app = new App({ name: "Paper Booth", version: "1.0.0" }, {});

app.ontoolinput = ({ arguments: args }) => {
  const slide = typeof args?.slide === "string" ? args.slide.trim() : "";
  if (slide) currentSlide = slide;
};

app.ontoolresult = (result) => {
  const sc = (result as { structuredContent?: Record<string, unknown> })?.structuredContent;
  const slide = typeof sc?.slide === "string" ? sc.slide.trim() : "";
  void checkBoothAndLoad(slide || currentSlide);
};

window.addEventListener("message", (event) => {
  if (!ALLOWED_ORIGINS.has(event.origin)) return;
  const msg = event.data;
  if (!msg || typeof msg !== "object") return;
  if (msg.type === "paperbooth:ready") {
    boothReady = true;
    setOffline(false);
    sendBridgeReady();
    if (currentSlide) {
      postToBooth({ type: "paperbooth:goto", slide: currentSlide });
    }
  } else if (msg.type === "paperbooth:ask" && typeof msg.text === "string" && canSendMessage) {
    void app.sendMessage({
      role: "user",
      content: [{ type: "text", text: msg.text }],
    });
  } else if (msg.type === "paperbooth:pin_context" && canUpdateContext) {
    if (msg.clear) {
      void app.updateModelContext({ content: [] }).catch(() => {});
    } else if (typeof msg.text === "string") {
      const label = typeof msg.label === "string" && msg.label.trim() ? msg.label.trim() : "Paper Booth Slide";
      void app
        .updateModelContext({
          content: [
            {
              type: "text",
              text: msg.text,
              _meta: {
                "com.google.antigravity/ui": { label },
              },
            } as unknown as { type: "text"; text: string },
          ],
        })
        .catch(() => {});
    }
  } else if (msg.type === "paperbooth:reload_frame") {
    void checkBoothAndLoad(currentSlide, true);
  }
});

frame?.addEventListener("load", () => {
  sendBridgeReady();
});

retryBtn?.addEventListener("click", async () => {
  if (retryBtn) retryBtn.disabled = true;
  setOffline(true, "Connecting to local Paper Booth server…");
  try {
    if (canCallServerTools) {
      await app.callServerTool({
        name: "open_paper_booth",
        arguments: currentSlide ? { slide: currentSlide } : {},
      });
    }
  } catch {
    // Fall through to direct check/reload.
  }
  await checkBoothAndLoad(currentSlide, true);
  if (retryBtn) retryBtn.disabled = false;
});

async function boot(): Promise<void> {
  try {
    await app.connect();
    const caps = app.getHostCapabilities() as Record<string, unknown> | undefined;
    canSendMessage = Boolean(caps?.message);
    canUpdateContext = Boolean(caps?.updateModelContext);
    canCallServerTools = Boolean(caps?.serverTools);
    sendBridgeReady();
  } catch {
    // Allow standalone preview even if host handshake is absent.
  }
  await checkBoothAndLoad(currentSlide);
}

void boot();
