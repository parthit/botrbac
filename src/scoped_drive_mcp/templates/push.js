// Settings → Notifications: turns push notifications on or off for this browser.
// The server lists the ids (sha256 of the address, first 32 hex digits) of the browsers
// it sends to, so this page can say whether this one is among them.
"use strict";
(function () {
  var box = document.getElementById("push");
  if (!box) return;
  var status = box.querySelector("[data-push-status]");
  var button = box.querySelector("[data-push-toggle]");
  var hint = box.querySelector("[data-push-ios]");
  var key = box.getAttribute("data-push-key");
  var csrf = box.getAttribute("data-csrf");
  var known = (box.getAttribute("data-push-ids") || "").split(",").filter(Boolean);

  function say(text) { status.textContent = text; }

  var standalone = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  var ios = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    if (ios && !standalone) {
      hint.hidden = false;
      say("On iPhone and iPad, add this site to your Home Screen first, then open it from there.");
    } else {
      say("This browser can’t show notifications from websites.");
    }
    return;
  }

  function unb64(text) {
    var pad = "=".repeat((4 - (text.length % 4)) % 4);
    var raw = atob((text + pad).replace(/-/g, "+").replace(/_/g, "/"));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function idOf(endpoint) {
    return crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint)).then(function (buf) {
      return Array.from(new Uint8Array(buf)).map(function (b) {
        return b.toString(16).padStart(2, "0");
      }).join("").slice(0, 32);
    });
  }

  function post(path, fields) {
    var body = new FormData();
    body.append("csrf", csrf);
    Object.keys(fields).forEach(function (k) { body.append(k, fields[k]); });
    return fetch(path, {
      method: "POST", body: body, credentials: "same-origin",
      headers: { Accept: "application/json" }
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || "The server refused. Reload the page and try again.");
        return data;
      });
    });
  }

  var registration = null;
  var on = false;

  function show() {
    button.hidden = false;
    button.disabled = false;
    button.textContent = on ? "Turn off for this browser" : "Turn on for this browser";
    if (Notification.permission === "denied") {
      say("Notifications are blocked for this site in your browser’s settings.");
      button.hidden = !on;
    } else {
      say(on ? "On for this browser." : "Off for this browser.");
    }
  }

  function turnOn() {
    return Notification.requestPermission().then(function (perm) {
      if (perm !== "granted") throw new Error("Notifications were not allowed.");
      return registration.pushManager.getSubscription();
    }).then(function (sub) {
      return sub || registration.pushManager.subscribe({
        userVisibleOnly: true, applicationServerKey: unb64(key)
      });
    }).then(function (sub) {
      return post("/push/subscribe", { subscription: JSON.stringify(sub.toJSON()) })
        .catch(function (err) {
          // The server did not keep it: don't leave this browser subscribed for nothing.
          return sub.unsubscribe().then(function () { throw err; }, function () { throw err; });
        });
    }).then(function () { on = true; });
  }

  function turnOff() {
    return registration.pushManager.getSubscription().then(function (sub) {
      if (!sub) return null;
      var endpoint = sub.endpoint;
      return sub.unsubscribe().then(function () {
        return post("/push/unsubscribe", { endpoint: endpoint });
      });
    }).then(function () { on = false; });
  }

  button.addEventListener("click", function () {
    button.disabled = true;
    say(on ? "Turning off…" : "Turning on…");
    (on ? turnOff() : turnOn()).then(show, function (err) {
      show();
      say(err && err.message ? err.message : "That didn’t work. Try again.");
    });
  });

  navigator.serviceWorker.register("/sw.js", { scope: "/" }).then(function (reg) {
    registration = reg;
    return navigator.serviceWorker.ready;
  }).then(function () {
    return registration.pushManager.getSubscription();
  }).then(function (sub) {
    if (!sub) return false;
    // A subscription made with another server key cannot be sent to: start over.
    var current = sub.options && sub.options.applicationServerKey;
    if (current && btoa(String.fromCharCode.apply(null, new Uint8Array(current)))
        .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "") !== key) {
      return sub.unsubscribe().then(function () { return false; });
    }
    return idOf(sub.endpoint).then(function (id) { return known.indexOf(id) !== -1; });
  }).then(function (isOn) {
    on = isOn;
    show();
  }, function () {
    say("Notifications couldn’t be set up in this browser.");
  });
})();
