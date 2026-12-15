// Bot RBAC's service worker: shows push notifications, nothing else. It has no fetch
// handler, so it never answers or caches a page request.
//
// A push carries only an Inbox key ({"item": "request:<id>"}). The words shown are fixed
// here, so no app name, file name or assistant's words reach the lock screen.
"use strict";

var MESSAGES = {
  request: "An assistant is asking for access",
  peer: "Someone you are paired with is asking you for something",
  drop: "Someone you are paired with sent you a file"
};
var ITEM = /^(request|peer|drop):[A-Za-z0-9_-]{1,64}$/;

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
    })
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
