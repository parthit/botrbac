// Bot RBAC's service worker: shows push notifications and the number on the app's icon, and
// tells open pages that something came in (ui.js then looks), nothing else. It has no fetch handler, so it never answers or caches a page request.
//
// A push carries only an Inbox key ({"item": "request:<id>"}). The words shown are fixed
// here, so no app name, file name or assistant's words reach the lock screen.
"use strict";

var MESSAGES = {
  request: "An assistant is asking for access",
  peer: "Someone you are paired with is asking you for something",
  drop: "Someone you are paired with sent you a file",
  ask: "Someone you are paired with asked you something, or answered",
  askme: "An assistant wrote something for you to check",
  org: "There is news from an organization",
  handoff: "A handoff changed",
  list: "A shared task list changed",
  limit: "A limit you set was reached",
  command: "An agent on your computer asks to do something its role blocks"
};
var ITEM = /^(request|peer|drop|ask|askme|org|limit|handoff|list|command):[A-Za-z0-9_-]{1,64}$/;

// One more waits: add it to the number the last page left (ui.js), which the next page
// opened sets right. The number is all the "badge" cache holds.
function countOne() {
  if (!self.navigator.setAppBadge) return Promise.resolve();
  return self.caches.open("badge").then(function (kept) {
    return kept.match("/badge").then(function (was) {
      return was ? was.text() : "0";
    }).then(function (text) {
      var n = (parseInt(text, 10) || 0) + 1;
      return kept.put("/badge", new Response(String(n))).then(function () {
        return self.navigator.setAppBadge(n);
      });
    });
  }).catch(function () {}); // the notification is what matters
}

// Open pages look again by themselves. The message says nothing about what came in.
function tellPages() {
  return self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (wins) {
    wins.forEach(function (w) { w.postMessage("inbox"); });
  }).catch(function () {});
}

self.addEventListener("push", function (event) {
  var item = "";
  try {
    var data = event.data ? event.data.json() : {};
    if (data && typeof data.item === "string" && ITEM.test(data.item)) item = data.item;
  } catch (e) {
    item = "";
  }
  var body = item ? MESSAGES[item.split(":")[0]] : "Something is waiting in your Inbox";
  event.waitUntil(
    self.registration.showNotification("Bot RBAC", {
      body: body,
      icon: "/icons/icon-192.png",
      badge: "/icons/icon-192.png",
      tag: item || "inbox",
      data: { item: item }
    }).then(countOne).finally(tellPages) // also when it could not be shown
  );
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var item = event.notification.data && event.notification.data.item;
  var path = item && ITEM.test(item) ? "/inbox?item=" + encodeURIComponent(item) : "/inbox";
  var target = new URL(path, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (wins) {
      for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        if (new URL(w.url).origin === self.location.origin && "navigate" in w) {
          return w.focus().then(function (f) { return (f || w).navigate(target); });
        }
      }
      return self.clients.openWindow(target);
    })
  );
});
