// Runs in the page's own world before the page's scripts, only while an assistant holds a
// tab under "Only these sites" or "Look only" (sw.js registers it then). Chrome's request
// rules never see WebRTC, so in a held page this takes RTCPeerConnection away. A newer
// Chrome also blocks it itself there (rules.js, NO_CALLS); this is for the others.
//
// It runs in every page loaded meanwhile, the person's too, so it has to tell them apart:
// a held page's answer carries a Server-Timing mark, which Chrome adds for the tabs an
// assistant holds (rules.js, pageRules). Best effort: docs/tab-guard.md says what gets round it.
(() => {
  const NAMES = ["RTCPeerConnection", "webkitRTCPeerConnection"];
  // Taken away for good (below) and not merely changed by the page.
  const gone = (w) => {
    const now = Object.getOwnPropertyDescriptor(w, NAMES[0]);
    return Boolean(now && !now.configurable && now.get);
  };
  function held() {
    const [page] = performance.getEntriesByType("navigation");
    if (page?.serverTiming?.some((t) => t.name === "botrbac-held")) return true;
    if (/^https?:$/.test(location.protocol)) return false;
    // A page with no address of its own (a new empty frame or window, srcdoc, data:,
    // blob:) goes by the page that made it. One that cannot see who did is held.
    try {
      return parent !== self ? gone(parent) : !opener || gone(opener);
    } catch {
      return true;
    }
  }
  if (!held()) return;
  // A setter that does nothing: pages that patch RTCPeerConnection do not stop on it.
  for (const name of NAMES) Object.defineProperty(self, name, { get() {}, set() {}, configurable: false });
})();
