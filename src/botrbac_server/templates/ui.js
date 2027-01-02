(function () {
  // Scripts run: the Menu button works, so the no-script menu link (base.html) is hidden.
  document.documentElement.classList.add("js");
  // Services, Assistants and Roles moved from Settings to Connections. A browser never
  // sends the #part of a link, so old links such as /settings#assistants are moved here.
  if (location.pathname === "/settings" &&
      /^#(services|assistants|roles|role-card-|app-|connection-|other-people|missing-wakeups|new-role|disconnect-all|rename-|role-|edit-|add-|move-|features-|reach-|bound-|no-role-)/.test(location.hash)) {
    location.replace("/connections" + location.hash);
    return;
  }
  var navBtn = document.querySelector(".nav-toggle");
  var nav = document.getElementById("site-nav");
  // The number on the app's icon (a Home Screen or installed app): what the Inbox shows.
  // It is kept for sw.js too, which adds one for each notification until a page is opened.
  function iconCount() {
    if (!nav || !nav.hasAttribute("data-inbox-count") || !navigator.setAppBadge) return;
    var inboxCount = parseInt(nav.getAttribute("data-inbox-count"), 10) || 0;
    // 0 takes the number away. A browser that does not allow it changes nothing here.
    navigator.setAppBadge(inboxCount).catch(function () {});
    if (window.caches) {
      caches.open("badge").then(function (kept) {
        return kept.put("/badge", new Response(String(inboxCount)));
      }).catch(function () {});
    }
  }
  iconCount();
  window.__iconCount = iconCount;
  if (navBtn && nav) {
    // The phone menu is a fixed overlay: close it on Escape, on a click or tap outside it,
    // and when focus moves past it, so focus never sits on content hidden underneath.
    var setNav = function (open, returnFocus) {
      nav.classList.toggle("open", open);
      navBtn.setAttribute("aria-expanded", open ? "true" : "false");
      if (!open && returnFocus) navBtn.focus();
    };
    var navOpen = function () { return nav.classList.contains("open"); };
    navBtn.addEventListener("click", function () { setNav(!navOpen(), false); });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape" || !navOpen()) return;
      setNav(false, true);
    });
    document.addEventListener("click", function (event) {
      if (navOpen() && !nav.contains(event.target) && !navBtn.contains(event.target)) setNav(false, false);
    });
    nav.addEventListener("focusout", function (event) {
      var to = event.relatedTarget;
      if (navOpen() && to && !nav.contains(to) && to !== navBtn) setNav(false, false);
    });
  }

  function fallbackCopy(value) {
    var area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.style.position = "absolute";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (err) { /* ignore */ }
    area.remove();
    return ok;
  }

  document.addEventListener("click", function (event) {
    var btn = event.target.closest("[data-copy]");
    if (!btn) return;
    var value = btn.getAttribute("data-copy") || "";
    // The label and width are taken once, so a second click while it says "Copied"
    // neither keeps "Copied" as the label nor holds the button at that width.
    if (btn.__label == null) {
      btn.__label = btn.textContent;
      // Hold the button's width so the shorter "Copied" does not pull the row in.
      btn.style.minWidth = btn.getBoundingClientRect().width + "px";
    }
    var label = btn.__label;
    // Only say "Copied" when it was, and say it to screen readers too.
    var done = function (ok) {
      btn.textContent = ok ? "Copied" : "Copy failed";
      announce(ok ? "ok" : "error", ok ? "Copied to the clipboard." : "Could not copy. Select the text and copy it yourself.");
      window.clearTimeout(btn.__copyTimer);
      btn.__copyTimer = window.setTimeout(function () {
        btn.textContent = label;
        btn.style.minWidth = "";
        btn.__label = null;
      }, 1500);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value).then(
        function () { done(true); },
        function () { done(fallbackCopy(value)); }
      );
    } else {
      done(fallbackCopy(value));
    }
  });

  // Example buttons that add a line to a textarea (Terminal role patterns).
  document.addEventListener("click", function (event) {
    var btn = event.target.closest("[data-insert]");
    if (!btn || btn.hasAttribute("data-starter")) return;
    var area = document.getElementById(btn.getAttribute("data-target") || "");
    if (!area) return;
    // One pattern, or several separated by new lines (a starter role).
    var adding = (btn.getAttribute("data-insert") || "").split("\n")
      .map(function (l) { return l.trim(); }).filter(Boolean);
    var lines = area.value.split("\n").map(function (l) { return l.trim(); });
    adding.forEach(function (line) {
      if (lines.indexOf(line) !== -1) return;
      area.value = area.value.replace(/\s*$/, "") + (area.value.trim() ? "\n" : "") + line + "\n";
      lines.push(line);
    });
    var name = btn.getAttribute("data-name");
    var nameField = name && area.form && area.form.querySelector('input[name="name"]');
    if (nameField && !nameField.value.trim()) nameField.value = name;
    area.dispatchEvent(new Event("input", { bubbles: true }));
    area.focus();
    announce("ok", adding.length === 1 ? "Added " + adding[0] + "." : "Added " + adding.length + " patterns.");
  });

  // The Terminal role page: tick boxes, the shell's programs and typed patterns are one
  // list. This keeps them in step: a tool a wider pattern already allows is marked, each
  // group counts what it allows, and All / Look only / None tick a whole group. Without
  // JavaScript the page still saves; the server works out the same list.
  var editor = document.querySelector("form[data-role-editor]");
  if (editor) {
    var each = function (list, fn) { Array.prototype.forEach.call(list, fn); };
    var area = editor.querySelector("#patterns");
    var programs = editor.querySelector("#programs");
    var sum = editor.querySelector("#role-sum");
    var shellOpen = editor.querySelector("#shell-open");
    var anything = editor.querySelector("#shell-anything");
    var anyNames = anything ? anything.getAttribute("data-names").split(" ") : [];
    var lines = function (text) {
      return (text || "").split(/\n/).map(function (l) { return l.trim(); }).filter(Boolean);
    };
    // The same rule as botrbac_cli/patterns.py `matches`.
    var matches = function (pattern, tool) {
      if (pattern === "*") return true;
      var isEvent = pattern.indexOf("event/") === 0;
      if (isEvent !== (tool.indexOf("event/") === 0)) return false;
      if (isEvent) { pattern = pattern.slice(6); tool = tool.slice(6); }
      var cut = pattern.indexOf("/"), at = tool.indexOf("/");
      if (cut < 0 || at < 0) return false;
      var pServer = pattern.slice(0, cut), pTool = pattern.slice(cut + 1);
      if (pServer !== "*" && pServer !== tool.slice(0, at)) return false;
      var name = tool.slice(at + 1);
      if (pTool === "*") return true;
      if (pTool.slice(-1) === "*") return name.indexOf(pTool.slice(0, -1)) === 0;
      return name === pTool;
    };
    var refresh = function () {
      var wide = lines(area && area.value).filter(function (p) { return p.slice(-1) === "*"; });
      each(editor.querySelectorAll("input[data-all]:checked"), function (b) { wide.push(b.value); });
      var allowed = 0, tools = 0, shell = false;
      each(editor.querySelectorAll("[data-group]"), function (group) {
        var mine = group.querySelectorAll("input[data-tool]"), on = 0;
        each(mine, function (box) {
          var via = "";
          for (var i = 0; i < wide.length && !via; i++) if (matches(wide[i], box.value)) via = wide[i];
          var covered = !!via && !box.checked;
          box.parentNode.classList.toggle("is-covered", covered);
          var note = box.parentNode.querySelector("[data-via]");
          if (note) note.textContent = covered ? "allowed by " + via : "";
          if (box.checked || via) { on++; if (box.hasAttribute("data-shell")) shell = true; }
        });
        if (!mine.length || mine[0].value.indexOf("event/") !== 0) { allowed += on; tools += mine.length; }
        var count = group.querySelector("[data-count]");
        if (count) count.textContent = on + " of " + mine.length + " allowed";
      });
      var names = [];
      each(editor.querySelectorAll("input[data-program]:checked"), function (b) { names.push(b.getAttribute("data-program")); });
      (programs ? programs.value : "").split(/[,\s]+/).forEach(function (n) { if (n) names.push(n.replace(/^cmd\//, "")); });
      lines(area && area.value).forEach(function (p) { if (p.indexOf("cmd/") === 0) names.push(p.slice(4)); });
      if (shellOpen) shellOpen.hidden = names.length > 0;
      if (anything) {
        var free = names.filter(function (n, i) {
          if (names.indexOf(n) !== i) return false;
          if (n.slice(-1) === "*") return anyNames.some(function (k) { return k.indexOf(n.slice(0, -1)) === 0; });
          return anyNames.indexOf(n.replace(/-?[0-9][0-9.]*$/, "")) !== -1 || anyNames.indexOf(n) !== -1;
        });
        anything.hidden = !free.length;
        anything.querySelector("[data-which]").textContent = free.join(", ");
      }
      if (sum) {
        var everything = lines(area && area.value).indexOf("*") !== -1;
        var text = everything ? "Allows every tool." : "Allows " + allowed + " of the " + tools + " tools listed.";
        if (everything || shell) {
          text += names.length ? " The shell may run only: " + names.join(", ") + "." : " The shell may run any program.";
        } else {
          text += " No shell.";
        }
        sum.textContent = text;
        sum.hidden = false;
      }
    };
    each(editor.querySelectorAll("[data-quick]"), function (quick) { quick.hidden = false; });
    editor.addEventListener("change", refresh);
    editor.addEventListener("input", refresh);
    editor.addEventListener("click", function (event) {
      // data-preset, not data-pick: [data-pick] marks Google Drive pick buttons below.
      var preset = event.target.closest("[data-preset]");
      if (!preset) return;
      var group = preset.closest("[data-group]"), how = preset.getAttribute("data-preset");
      each(group.querySelectorAll("input[data-tool]"), function (box) {
        box.checked = how === "all" || (how === "read" && box.hasAttribute("data-read"));
      });
      // "All" ticks what is listed today. Tools added later stay a separate, explicit tick.
      if (how !== "all") each(group.querySelectorAll("input[data-all]"), function (box) { box.checked = false; });
      refresh();
      var count = group.querySelector("[data-count]");
      announce("ok", count ? count.textContent : "Changed.");
    });
    // A template replaces what is ticked: its tools become ticks, its shell programs go
    // to the programs box, and only what has no tick box is left as a pattern.
    document.addEventListener("click", function (event) {
      var btn = event.target.closest("[data-starter]");
      if (!btn) return;
      var wanted = lines(btn.getAttribute("data-insert"));
      var known = {}, left = [], progs = [];
      each(editor.querySelectorAll('input[name="tool"]'), function (box) { box.checked = false; known[box.value] = box; });
      wanted.forEach(function (p) {
        if (known[p]) known[p].checked = true;
        else if (p.indexOf("cmd/") === 0) progs.push(p.slice(4));
        else left.push(p);
      });
      if (programs) programs.value = progs.join(" ");
      if (area) area.value = left.join("\n") + (left.length ? "\n" : "");
      var nameField = editor.querySelector('input[name="name"]');
      var starterNames = [];
      each(document.querySelectorAll("[data-starter]"), function (b) {
        starterNames.push(b.getAttribute("data-name"));
        b.setAttribute("aria-pressed", b === btn ? "true" : "false");
      });
      if (nameField && (!nameField.value.trim() || starterNames.indexOf(nameField.value.trim()) !== -1)) {
        nameField.value = btn.getAttribute("data-name") || "";
      }
      refresh();
      announce("ok", "Filled in " + btn.getAttribute("data-name") + ". " + (sum ? sum.textContent : ""));
    });
    refresh();
  }

  // A role picker on the Terminals page changes nothing until its button is pressed:
  // say so while the choice differs from what is saved.
  Array.prototype.forEach.call(document.querySelectorAll("form[data-role-pick]"), function (form) {
    var select = form.querySelector("select"), button = form.querySelector("button");
    var note = form.querySelector("[data-unsaved]");
    if (!select || !button) return;
    var saved = select.getAttribute("data-saved");
    var sync = function () {
      var changed = select.value !== saved;
      button.classList.toggle("primary", changed);
      if (note) note.hidden = !changed;
    };
    select.addEventListener("change", sync);
    sync();  // a browser may restore the select's choice after a reload
  });

  // Terminal setup: an agent picker that rewrites one copyable command. Without
  // JavaScript the picker stays hidden and every agent's command is listed instead.
  Array.prototype.forEach.call(document.querySelectorAll("[data-agent-pick]"), function (pick) {
    var select = pick.querySelector("select");
    var input = select && document.getElementById(select.getAttribute("data-target") || "");
    var button = input && input.parentNode.querySelector("[data-copy]");
    if (!button) return;
    pick.hidden = false;
    var way = pick.parentNode;
    Array.prototype.forEach.call(way.querySelectorAll("[data-nojs-only]"), function (el) { el.hidden = true; });
    var sync = function () {
      input.textContent = select.value;
      button.setAttribute("data-copy", select.value);
      button.setAttribute("aria-label", "Copy: " + select.value);
    };
    select.addEventListener("change", sync);
    sync();  // a browser may restore the select's choice after a reload
  });

  // ---- Row actions without a full page reload --------------------------------
  // Forms marked data-async (Allow, Remove, Share, Stop sharing, Disconnect) post in the
  // background and update only their own row. The server answers JSON when asked for it
  // and still redirects a plain form post, so the page works without JavaScript too.

  // One persistent live region (in base.html) carries every announcement. Writing into a
  // region that already exists is announced reliably; inserting a new role=status node is not.
  var live = document.getElementById("live");
  var liveAlert = document.getElementById("live-alert");
  function announce(kind, message) {
    var region = kind === "ok" ? live : (liveAlert || live);
    if (!region || !message) return;
    region.textContent = "";
    // A fresh write on the next tick so the same message twice is still announced.
    window.setTimeout(function () { region.textContent = message; }, 60);
  }
  window.__announce = announce;

  // An error about one field is repeated under that field, tied to it, and the field gets
  // focus, so a screen reader reads the field and what is wrong with it together. The
  // message at the top stays. False when the page has no such field.
  function fieldError(id, message) {
    var field = id && document.getElementById(id);
    if (!field || !message) return false;
    // A set of tick boxes or choices is one field: the message goes under its legend.
    var group = field.tagName === "FIELDSET";
    for (var fold = field.closest("details"); fold; fold = fold.parentNode.closest("details")) fold.open = true;
    // data-needs="use=api": the field shows only with that choice made, so make it.
    var needs = (field.getAttribute("data-needs") || "").split("=");
    if (needs[1]) field.form.elements[needs[0]].value = needs[1];
    var note = document.getElementById(id + "-error");
    if (!note) {
      note = document.createElement("p");
      note.className = "field-error";
      note.id = id + "-error";
      if (group) field.insertBefore(note, field.querySelector("legend").nextSibling);
      else (field.closest("label") || field).insertAdjacentElement("afterend", note);
      field.setAttribute("aria-describedby", ((field.getAttribute("aria-describedby") || "") + " " + note.id).trim());
    }
    note.textContent = message;
    if (!group) field.setAttribute("aria-invalid", "true");
    // Changing the field takes the mark away: it is about what was sent, not what is there now.
    field.addEventListener("input", function clear() {
      field.removeEventListener("input", clear);
      field.removeAttribute("aria-invalid");
      var rest = (field.getAttribute("aria-describedby") || "").split(" ").filter(function (one) {
        return one !== note.id;
      }).join(" ");
      if (rest) field.setAttribute("aria-describedby", rest);
      else field.removeAttribute("aria-describedby");
      note.remove();
    });
    (group ? field.querySelector("input") || field : field).focus();
    return true;
  }

  // A flash rendered with the page is not announced on load; read it out once. One tied to
  // a field is read with the field instead.
  var pageFlash = document.querySelector("#main > .flash:not([id])");
  var pageFlashField = pageFlash && pageFlash.getAttribute("data-field");
  if (pageFlash && !fieldError(pageFlashField, pageFlash.textContent.trim())) announce(pageFlash.classList.contains("error") ? "error" : "ok", pageFlash.textContent.trim());

  // Every notice can be closed. The button is added here, so a page without JavaScript
  // shows the message with nothing that does not work.
  function addDismiss(note) {
    if (!note || note.querySelector(":scope > button.dismiss")) return;
    var text = document.createElement("span");
    text.className = "note-text";
    while (note.firstChild) text.appendChild(note.firstChild);
    note.appendChild(text);
    var close = document.createElement("button");
    close.type = "button";
    close.className = "dismiss";
    close.setAttribute("aria-label", "Dismiss");
    close.textContent = "\u00d7";
    note.appendChild(close);
    note.classList.add("dismissable");
  }
  function setNote(note, message) {
    var text = note.querySelector(":scope > .note-text");
    if (text) text.textContent = message;
    else { note.textContent = message; addDismiss(note); }
  }
  Array.prototype.forEach.call(document.querySelectorAll("#main > .flash"), addDismiss);
  document.addEventListener("click", function (event) {
    var close = event.target.closest("button.dismiss");
    if (!close) return;
    var note = close.parentNode;
    var back = note.__returnFocus;
    if (note === toast) { note.hidden = true; window.clearTimeout(toastTimer); }
    else note.remove();
    if (back && document.contains(back)) back.focus();
  });

  var toast = null;
  var toastTimer = null;
  function inView(el) {
    var r = el.getBoundingClientRect();
    return r.bottom > 64 && r.top < window.innerHeight;
  }

  function showFlash(kind, message) {
    var main = document.getElementById("main");
    if (!main || !message) return;
    var cls = kind === "ok" ? "ok" : "error";
    announce(cls, message);
    // A flash already at the top (from the last page load) is stale now. Update it in place
    // so nothing moves; if it is on screen that is all the person needs to see.
    var old = main.querySelectorAll(":scope > .flash:not([id])");
    for (var i = 1; i < old.length; i++) old[i].remove();
    if (old.length) {
      old[0].className = "flash dismissable " + cls;
      old[0].removeAttribute("role");
      setNote(old[0], message);
      if (inView(old[0])) { if (toast) toast.hidden = true; return; }
    }
    // Otherwise show a fixed toast by the bottom edge: no layout shift, and visible on a
    // long phone list where the top of the page is far away.
    if (!toast) {
      // Announced through the live region above, so the toast itself is not a live region.
      toast = document.createElement("div");
      toast.textContent = message;
      addDismiss(toast);
      document.body.appendChild(toast);
    }
    toast.className = "toast dismissable " + cls;
    setNote(toast, message);
    toast.hidden = false;
    window.clearTimeout(toastTimer);
    // An error stays until it is closed, or the next message takes its place: there is no
    // hurry to read what went wrong.
    if (cls === "ok") toastTimer = window.setTimeout(function () { toast.hidden = true; }, 4000);
  }

  function flipRow(form) {
    var key = form.getAttribute("data-flip");
    var row = form.closest("[data-row]");
    if (!key || !row) return;
    var next = row.getAttribute("data-" + key) === "on" ? "off" : "on";
    // A shortcut's Allow / Share acts on its target, so every row on the page for that
    // same item (the target itself, other shortcuts to it) changes with it.
    var rows = [row];
    var target = row.getAttribute("data-acts-on");
    if (target) {
      var all = document.querySelectorAll("[data-row][data-acts-on]");
      for (var j = 0; j < all.length; j++) {
        if (all[j] !== row && all[j].getAttribute("data-acts-on") === target) rows.push(all[j]);
      }
    }
    rows.forEach(function (r) {
      r.setAttribute("data-" + key, next);
      var parts = r.querySelectorAll("[data-" + key + "-when]");
      for (var i = 0; i < parts.length; i++) {
        parts[i].hidden = parts[i].getAttribute("data-" + key + "-when") !== next;
      }
    });
    // Keep keyboard focus on the row: move it to the button that replaced this one.
    // When no button replaced it (the item is still covered by a folder), stay on the row.
    var shown = row.querySelector("form[data-flip='" + key + "']:not([hidden]) button") || rowTarget(row);
    if (shown) shown.focus();
  }

  function rowTarget(row) {
    // The row's own action is the natural next stop; else its first link.
    return row && (row.querySelector("form:not([hidden]) button") || row.querySelector("a[href]"));
  }

  function removeRow(form) {
    var row = form.closest("[data-row]");
    if (!row) return;
    var body = row.parentNode;
    var hadFocus = row.contains(document.activeElement);
    var next = row.nextElementSibling;
    while (next && !next.hasAttribute("data-row")) next = next.nextElementSibling;
    var prev = row.previousElementSibling;
    while (prev && !prev.hasAttribute("data-row")) prev = prev.previousElementSibling;
    // A row's Change panel (Sharing) lives in the next table row; it goes with it.
    var panel = row.nextElementSibling;
    if (panel && panel.classList.contains("edit-row")) panel.remove();
    row.remove();
    var target = rowTarget(next) || rowTarget(prev);
    if (body && !body.querySelector("tr, li")) {
      var list = body.closest("[data-list]");
      if (list) list.hidden = true;
      var scope = list ? list.parentNode : document;
      var empty = scope.querySelector("[data-empty]");
      if (empty) {
        empty.hidden = false;
        target = empty.querySelector("h2, h3, p");
        if (target) target.tabIndex = -1;
      }
    }
    // Do not leave keyboard focus on <body> after its button disappeared.
    if (hadFocus || document.activeElement === document.body) {
      if (target) target.focus();
      else {
        var main = document.getElementById("main");
        if (main) { main.tabIndex = -1; main.focus(); }
      }
    }
  }

  // The Allowed tab's number follows Allow / Remove on the same page.
  function setAllowCount(n) {
    var count = document.querySelector('.tabs a[href="/files?tab=allowed"] .count');
    if (count) count.textContent = String(n);
    var next = document.getElementById("next-assistant");
    if (next) {
      next.hidden = !n;
      // One main button at a time: picking files is it until something is allowed.
      var pick = document.getElementById("pick-drive");
      if (pick) pick.classList.toggle("primary", !n);
    }
    // The "waiting to connect" banner (_waiting.html) follows too.
    var waiting = document.getElementById("unfinished-connection");
    if (!waiting) return;
    Array.prototype.forEach.call(waiting.querySelectorAll("[data-waiting]"), function (part) {
      part.hidden = (part.getAttribute("data-waiting") === "yes") !== n > 0;
    });
    waiting.querySelector("a.btn").classList.toggle("primary", n > 0);
  }

  // Tabs stay on one row and scroll sideways on a narrow screen; keep the current one in view.
  Array.prototype.forEach.call(document.querySelectorAll(".tabs"), function (tabs) {
    var on = tabs.querySelector("[aria-current]");
    if (!on || tabs.scrollWidth <= tabs.clientWidth) return;
    var left = on.getBoundingClientRect().left - tabs.getBoundingClientRect().left;
    if (left + on.offsetWidth > tabs.clientWidth) tabs.scrollLeft = left - 16;
  });

  if (window.fetch && window.URLSearchParams && window.FormData) window.__asyncForms = true;

  // ---- Confirm -------------------------------------------------------------------
  // An in-page dialog instead of the browser's confirm(). data-confirm is the question,
  // data-confirm-action the button label, and data-confirm-check (a field name) with
  // data-confirm-check-label adds one optional checkbox that posts <name>=on.
  function askConfirm(form) {
    var ask = form.getAttribute("data-confirm");
    if (!ask) return Promise.resolve(true);
    if (typeof HTMLDialogElement !== "function") return Promise.resolve(window.confirm(ask));
    return new Promise(function (resolve) {
      var dlg = document.createElement("dialog");
      dlg.className = "confirm";
      var text = document.createElement("p");
      text.id = "confirm-text";
      text.textContent = ask;
      dlg.setAttribute("aria-labelledby", "confirm-text");
      dlg.appendChild(text);
      var checkName = form.getAttribute("data-confirm-check");
      var box = null;
      if (checkName) {
        var label = document.createElement("label");
        box = document.createElement("input");
        box.type = "checkbox";
        label.appendChild(box);
        label.appendChild(document.createTextNode(" " + (form.getAttribute("data-confirm-check-label") || checkName)));
        dlg.appendChild(label);
      }
      var row = document.createElement("div");
      row.className = "actions";
      var cancel = document.createElement("button");
      cancel.type = "button";
      cancel.textContent = "Cancel";
      var ok = document.createElement("button");
      ok.type = "button";
      var submit = form.querySelector("button[type=submit], button:not([type])");
      ok.className = form.hasAttribute("data-confirm-danger") || (submit && submit.classList.contains("danger")) ? "danger" : "primary";
      ok.textContent = form.getAttribute("data-confirm-action") ||
        (submit ? (submit.childNodes[0] && submit.childNodes[0].textContent || "").trim() : "") || "Confirm";
      row.appendChild(cancel);
      row.appendChild(ok);
      dlg.appendChild(row);
      var settled = false;
      function done(value) {
        if (settled) return;
        settled = true;
        if (checkName) {
          var old = form.querySelector('input[data-from-confirm]');
          if (old) old.remove();
          if (value && box && box.checked) {
            var hidden = document.createElement("input");
            hidden.type = "hidden";
            hidden.name = checkName;
            hidden.value = "on";
            hidden.setAttribute("data-from-confirm", "");
            form.appendChild(hidden);
          }
        }
        if (dlg.open) dlg.close();
        dlg.remove();
        if (submit && !value) submit.focus();
        resolve(value);
      }
      cancel.addEventListener("click", function () { done(false); });
      ok.addEventListener("click", function () { done(true); });
      dlg.addEventListener("cancel", function (event) { event.preventDefault(); done(false); });
      dlg.addEventListener("click", function (event) { if (event.target === dlg) done(false); });
      document.body.appendChild(dlg);
      dlg.showModal();
      cancel.focus();
    });
  }
  window.__askConfirm = askConfirm;
  window.__showFlash = function (k, m) { showFlash(k, m); };

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.hasAttribute || !form.hasAttribute("data-async")) return;
    if (!window.fetch || !window.URLSearchParams || !window.FormData) return;
    event.preventDefault();
    if (form.getAttribute("aria-busy") === "true") return;
    askConfirm(form).then(function (yes) {
      if (!yes) return;
      if (form.hasAttribute("data-refresh")) sendAndRefresh(form);
      else sendInPlace(form);
    });
  });

  // ---- Settings: update the changed sections only --------------------------------------
  // A wake-up change can touch more than its own card (a move empties one card and fills
  // another; "Answers other people" sits on a card but is set below). So after the change
  // the page is fetched again in the background and only those sections are swapped in.
  // Scroll position, other open panels and anything typed elsewhere on the page stay.
  var REFRESH = ["assistants", "other-people", "work"];

  function postForm(form) {
    return fetch(form.getAttribute("action"), {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams(new FormData(form)).toString(),
      credentials: "same-origin"
    }).then(function (response) {
      var type = response.headers.get("content-type") || "";
      if (type.indexOf("application/json") === -1) throw new Error("not json");
      return response.json();
    });
  }
  window.__postForm = postForm;


  // A section that acts as a tab answers by data attribute instead of id (see below).
  function sectionNow(id) {
    return document.getElementById(id) || document.querySelector('[data-hash-id="' + id + '"]');
  }

  function refreshSections(keepClosed) {
    return fetch(window.location.pathname + window.location.search, {
      headers: { Accept: "text/html" },
      credentials: "same-origin",
      cache: "no-store"
    })
      .then(function (response) {
        if (!response.ok) throw new Error("reload");
        return response.text();
      })
      .then(function (html) {
        var fresh = new DOMParser().parseFromString(html, "text/html");
        REFRESH.forEach(function (id) {
          var now = sectionNow(id);
          var next = fresh.getElementById(id);
          if (!now || !next) return;
          // Panels the person had open stay open, except the one they just used.
          var open = {};
          Array.prototype.forEach.call(now.querySelectorAll("details[open][id]"), function (d) {
            if (d.id !== keepClosed) open[d.id] = true;
          });
          now.innerHTML = next.innerHTML;
          Array.prototype.forEach.call(now.querySelectorAll("details[id]"), function (d) {
            if (open[d.id]) d.open = true;
          });
        });
        localTimes();
      });
  }

  function calm() {
    return !!window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  // A message shown inside the card the person is working in, where they are looking.
  function cardNote(cardId, kind, message) {
    var card = cardId && document.getElementById(cardId);
    if (!card) { showFlash(kind, message); return; }
    // An older success toast must not sit over this message.
    if (toast) { toast.hidden = true; window.clearTimeout(toastTimer); }
    var old = card.querySelectorAll(":scope > .flash.in-card");
    for (var i = 0; i < old.length; i++) old[i].remove();
    var note = document.createElement("div");
    note.className = "flash in-card " + (kind === "ok" ? "ok" : "error");
    note.textContent = message;
    addDismiss(note);
    var head = card.querySelector(":scope > .card-head, :scope > h3");
    if (head) head.insertAdjacentElement("afterend", note);
    else card.insertBefore(note, card.firstChild);
    announce(kind === "ok" ? "ok" : "error", message);
    var r = note.getBoundingClientRect();
    if (r.top < 72 || r.bottom > window.innerHeight) note.scrollIntoView({ block: "center", behavior: calm() ? "auto" : "smooth" });
    return note;
  }

  function sendAndRefresh(form) {
    var button = form.querySelector("button[type=submit], button:not([type])");
    var card = form.closest(".card[id]");
    var cardId = card ? card.id : "";
    var panel = form.closest("details[id]");
    var hadFocus = form.contains(document.activeElement);
    form.setAttribute("aria-busy", "true");
    if (button) button.disabled = true;
    var done = function () {
      form.removeAttribute("aria-busy");
      if (button) button.disabled = false;
    };
    postForm(form)
      .then(function (data) {
        var changed = typeof data.changed === "boolean" ? data.changed : data.ok;
        var after = changed ? refreshSections(data.ok && panel ? panel.id : "") : Promise.resolve();
        return after.then(function () {
          done();
          if (data.ok) {
            showFlash("ok", data.message);
            // Keep keyboard focus nearby when the button that had it was replaced.
            if (hadFocus && !document.contains(form)) {
              var target = cardId && document.getElementById(cardId);
              var heading = target ? target.querySelector("h3") : sectionNow("assistants") || document.querySelector("main h1");
              if (heading) { heading.tabIndex = -1; heading.focus({ preventScroll: true }); }
            }
          } else {
            var note = cardNote(cardId, "error", data.message);
            var back = cardId && document.getElementById(cardId);
            if (note && back) {
              var same = document.contains(form) ? button : back.querySelector("button[type=submit]");
              note.__returnFocus = same;
            }
            fieldError(data.field, data.message);
          }
        });
      })
      .catch(function () {
        done();
        cardNote(cardId, "error", "That did not save. Check your connection, reload the page and try again.");
      });
  }

  function sendInPlace(form) {
    var button = form.querySelector("button[type=submit], button:not([type])");
    form.setAttribute("aria-busy", "true");
    if (button) button.disabled = true;

    fetch(form.getAttribute("action"), {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/x-www-form-urlencoded"
      },
      body: new URLSearchParams(new FormData(form)).toString(),
      credentials: "same-origin"
    })
      .then(function (response) {
        var type = response.headers.get("content-type") || "";
        if (type.indexOf("application/json") === -1) throw new Error("not json");
        // Refusals (signed out, expired page, bad input) are JSON too and carry their own message.
        return response.json();
      })
      .then(function (data) {
        showFlash(data.ok ? "ok" : "error", data.message);
        if (!data.ok) fieldError(data.field, data.message);
        if (typeof data.allow_count === "number") setAllowCount(data.allow_count);
        var changed = typeof data.changed === "boolean" ? data.changed : data.ok;
        if (!changed) return;
        if (form.getAttribute("data-on-success") === "remove-row") removeRow(form);
        else flipRow(form);
      })
      .catch(function () {
        // A network failure or a server error page: say so instead of guessing.
        showFlash("error", "That did not save. Check your connection, reload the page and try again.");
      })
      .then(function () {
        form.removeAttribute("aria-busy");
        if (button) button.disabled = false;
      });
  }

  // ---- Times ---------------------------------------------------------------------
  // The server writes <time datetime="…" data-time>Nov 19, 2026, 23:58 UTC</time>. One rule
  // for every page, in the reader's own time zone: "5 minutes ago" / "3 hours ago" within a
  // day, otherwise "18 Nov, 21:29" (with the year only when it is not this year). The full
  // local date and time stays in the tooltip.
  function localTimes() {
    var nodes = document.querySelectorAll("time[data-time]");
    if (!nodes.length || !window.Intl || !Intl.DateTimeFormat) return;
    var full = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
    var opts = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
    var thisYear = new Intl.DateTimeFormat(undefined, opts);
    var otherYear = new Intl.DateTimeFormat(undefined, Object.assign({ year: "numeric" }, opts));
    var dayOpts = { day: "numeric", month: "short" };
    var dateThisYear = new Intl.DateTimeFormat(undefined, dayOpts);
    var dateOtherYear = new Intl.DateTimeFormat(undefined, Object.assign({ year: "numeric" }, dayOpts));
    var rel = Intl.RelativeTimeFormat ? new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }) : null;
    var now = new Date();
    Array.prototype.forEach.call(nodes, function (el) {
      var t = Date.parse(el.getAttribute("datetime") || "");
      if (isNaN(t)) return;
      var d = new Date(t);
      var secs = (now.getTime() - t) / 1000;
      var sameYear = d.getFullYear() === now.getFullYear();
      var text;
      if (el.getAttribute("data-time") === "date") text = (sameYear ? dateThisYear : dateOtherYear).format(d);
      else if (rel && secs >= -60 && secs < 60) text = "just now";
      else if (rel && secs >= 0 && secs < 3570) text = rel.format(-Math.round(secs / 60), "minute");
      else if (rel && secs >= 3570 && secs < 24 * 3600) text = rel.format(-Math.round(secs / 3600), "hour");
      else text = (sameYear ? thisYear : otherYear).format(d);
      el.textContent = text;
      el.title = full.format(d);
    });
  }
  localTimes();
  window.__localTimes = localTimes;

  // Activity: a heading for each day, in the reader's own time zone ("Today", "Yesterday",
  // "Mon 7 Dec"). Under an earlier day a row shows only its time, since the heading has the
  // date. Without this script the list stays flat, each row with its full date.
  function activityDays() {
    var list = document.querySelector("ol.activity");
    if (!list || !window.Intl || list.hasAttribute("data-days")) return;
    list.setAttribute("data-days", "");
    var timeOnly = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
    var dayName = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short" });
    var dayYear = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
    var now = new Date();
    function key(d) { return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate(); }
    var today = key(now);
    var y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    var yesterday = key(y);
    var last = null;
    Array.prototype.forEach.call(list.querySelectorAll(":scope > li.activity-row"), function (row) {
      var el = row.querySelector("time[datetime]");
      var t = el ? Date.parse(el.getAttribute("datetime")) : NaN;
      if (isNaN(t)) return;
      var d = new Date(t);
      var k = key(d);
      if (k !== today && el.getAttribute("data-time") !== "date") el.textContent = timeOnly.format(d);
      if (k === last) return;
      last = k;
      var label = k === today ? "Today" : k === yesterday ? "Yesterday"
        : (d.getFullYear() === now.getFullYear() ? dayName : dayYear).format(d);
      var head = document.createElement("li");
      head.className = "activity-day";
      var h = document.createElement("h2");
      h.textContent = label;
      head.appendChild(h);
      list.insertBefore(head, row);
    });
  }
  activityDays();

  // Files: All / Allowed / Not allowed, on the rows of this page. An item allowed through
  // its folder counts as allowed. The choice lasts for this tab, and a row that changes
  // state stays in view until the next choice, so it never vanishes under the pointer.
  function fileFilter(root) {
    var bar = (root || document).querySelector("[data-file-filter]");
    if (!bar) return;
    var list = document.querySelector("ul.files");
    if (!list || list.hasAttribute("data-filter-init")) return;
    list.setAttribute("data-filter-init", "");
    var empty = document.querySelector("[data-file-filter-empty]");
    function rows() { return Array.prototype.slice.call(list.querySelectorAll(":scope > li.file")); }
    // data-covered is set when the page is drawn. Removing a folder reloads the page (it has
    // no data-async), so it never goes stale here.
    function on(row) { return row.getAttribute("data-access") === "on" || row.hasAttribute("data-covered"); }
    // The counts follow each Allow or Remove at once; the rows shown change only on a choice.
    function count() {
      var all = rows();
      var counts = { all: all.length, on: all.filter(on).length };
      counts.off = counts.all - counts.on;
      Array.prototype.forEach.call(bar.querySelectorAll("[data-show]"), function (b) {
        var n = b.querySelector("[data-n]");
        if (n) n.textContent = counts[b.getAttribute("data-show")];
      });
    }
    function apply(show) {
      var shown = 0;
      rows().forEach(function (row) {
        var keep = show === "all" || (show === "on") === on(row);
        row.hidden = !keep;
        if (keep) shown++;
      });
      Array.prototype.forEach.call(bar.querySelectorAll("[data-show]"), function (b) {
        b.setAttribute("aria-pressed", String(b.getAttribute("data-show") === show));
      });
      count();
      if (empty) empty.hidden = shown > 0;
      try { sessionStorage.setItem("files-show", show); } catch (e) { /* private mode */ }
    }
    if (window.MutationObserver) {
      new MutationObserver(count).observe(list, { subtree: true, attributes: true, attributeFilter: ["data-access"] });
    }
    bar.hidden = false;
    bar.addEventListener("click", function (event) {
      var b = event.target.closest("[data-show]");
      if (b) apply(b.getAttribute("data-show"));
    });
    var saved = "all";
    try { saved = sessionStorage.getItem("files-show") || "all"; } catch (e) { /* private mode */ }
    apply(/^(all|on|off)$/.test(saved) ? saved : "all");
  }
  fileFilter();
  window.__fileFilter = fileFilter;

  // "Add from Google Drive", "Choose the file to approve", and each "Pick again" button.
  var pickButtons = document.querySelectorAll("#pick-drive, [data-pick]");
  if (!pickButtons.length) return;
  var pick = pickButtons[0];

  // Google's in-page picker runs in a frame and needs Google's cookies there. Every
  // iPhone and iPad browser (they all use WebKit) blocks those by default, and Google
  // then shows "Can't access your Google Account". There the pick buttons open the
  // picker as a full page on Google's site instead (POST /picker/redirect). Elsewhere
  // the note offers the full page to anyone whose browser blocks the frame's cookies.
  var ua = navigator.userAgent;
  var webkitOnly = /AppleWebKit/.test(ua) && !/Chrome|Chromium|Edg(?!iOS)|OPR|Android/.test(ua);
  // An iPad asks for desktop sites with a Mac user agent; only touch tells it apart.
  var ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  // The server sets this once Google's full page has failed in this session (it ignored
  // trigger_onepick or refused the request), so the buttons stop sending people there.
  var fullPageFailed = !!document.querySelector("[data-safari-note][data-fullpage-failed]");
  // On iPhone and iPad, someone who chose "Use the in-page picker instead" (because they
  // allowed cross-site tracking) keeps it on this device until they choose the full page.
  // Only a per-device convenience: storage can be missing or blocked, so every access is
  // guarded and the default (the full page) applies without it.
  var PICKER_PREF = "botrbac.pickerMode";
  function readPickerPref() {
    try { return window.localStorage.getItem(PICKER_PREF) || ""; } catch (e) { return ""; }
  }
  function savePickerPref(mode) {
    try {
      if (mode) window.localStorage.setItem(PICKER_PREF, mode);
      else window.localStorage.removeItem(PICKER_PREF);
    } catch (e) { /* not remembered; the default still works */ }
  }
  var preferInPage = readPickerPref() === "inpage";
  function fullPageFirst() { return ios && !fullPageFailed && !preferInPage; }
  function showNotes() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-safari-note]"), function (note) {
      function toggle(selector, on) {
        var el = note.querySelector(selector);
        if (el) el.hidden = !on;
      }
      if (ios) {
        toggle("[data-note-other]", false);
        toggle("[data-safari-ios]", fullPageFirst());
        toggle("[data-safari-ios-inpage]", !fullPageFailed && preferInPage);
        toggle("[data-safari-ios-failed]", fullPageFailed);
        toggle("[data-safari-ios-steps]", true);
      } else if (webkitOnly) {
        toggle("[data-safari-mac]", true);
      }
      note.hidden = false;
    });
  }
  showNotes();

  function loadPicker() {
    return new Promise(function (resolve, reject) {
      if (window.google && google.picker) { resolve(); return; }
      var script = document.createElement("script");
      script.src = "https://apis.google.com/js/api.js";
      script.async = true;
      script.onload = function () {
        window.gapi.load("picker", { callback: resolve, onerror: reject });
      };
      script.onerror = reject;
      document.head.appendChild(script);
    });
  }

  function safeBrowsePath(value) {
    // Same rule as the server's safe_next: a same-site path with no control characters.
    if (!value || value.charAt(0) !== "/" || value.indexOf("//") === 0 || value.indexOf("\\") !== -1 ||
        /[\u0000-\u0020\u007f]/.test(value)) {
      return "/files";
    }
    return value;
  }

  function grantPicked(docs) {
    var csrf = document.querySelector('meta[name="csrf"]');
    var token = csrf ? csrf.getAttribute("content") : "";
    var next = safeBrowsePath(pick.getAttribute("data-next"));
    var requestId = pick.getAttribute("data-request") || "";
    if (!/^[A-Za-z0-9_-]{22,64}$/.test(requestId)) requestId = "";

    function postForm(path, fields) {
      var body = new URLSearchParams();
      body.set("csrf", token || "");
      Object.keys(fields).forEach(function (key) {
        // A list is sent as one field per value (file_id=a&file_id=b).
        var value = fields[key];
        if (Array.isArray(value)) value.forEach(function (one) { body.append(key, one); });
        else body.set(key, value);
      });
      return fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString(),
        redirect: "manual",
        credentials: "same-origin"
      });
    }

    function httpError(response) {
      return response.type !== "opaqueredirect" && response.status >= 400;
    }

    function showServerPage(response) {
      return response.text().then(function (html) {
        document.open();
        document.write(html);
        document.close();
      });
    }

    // Everything picked goes in one request (the action bar's "allow"), which looks the
    // items up in Drive together. One request per item made a pick of ten take ten
    // times as long. The server takes at most BATCH_LIMIT (50) ids at a time.
    var chain = Promise.resolve();
    var ids = docs.map(function (doc) { return doc.id; });
    for (var start = 0; start < ids.length; start += 50) {
      (function (group) {
        chain = chain.then(function () {
          return postForm("/files/batch", { action: "allow", file_id: group, next: next })
            .then(function (response) {
              if (httpError(response)) {
                return showServerPage(response).then(function () { throw new Error("shown"); });
              }
            });
        });
      })(ids.slice(start, start + 50));
    }
    if (requestId && docs.length) {
      chain = chain.then(function () {
        return postForm("/requests/" + requestId + "/approve", {
          target_id: docs[0].id
        }).then(function (response) {
          if (httpError(response)) {
            return showServerPage(response).then(function () { throw new Error("shown"); });
          }
        });
      });
    }
    return chain.then(function () {
      // `next` is this page's own address, so showing the result is a reload.
      if (requestId) window.location.assign("/requests/" + encodeURIComponent(requestId));
      else window.location.reload();
    }).catch(function (err) {
      if (err && err.message === "shown") return;
      var note = document.getElementById("pick-error");
      if (note) note.hidden = false;
    });
  }

  function openPicker(cfg) {
    var view = new google.picker.DocsView(google.picker.ViewId.DOCS);
    view.setIncludeFolders(true);
    view.setSelectFolderEnabled(true);
    // "Pick again" opens Google's search already filled in with the item's name.
    var query = (pick.getAttribute("data-query") || "").slice(0, 200);
    if (query && typeof view.setQuery === "function") view.setQuery(query);
    // "Pick files in this folder" opens Google's window inside that folder: picking a
    // folder does not open the files already in it, so each is picked there.
    var parent = pick.getAttribute("data-parent") || "";
    if (/^[A-Za-z0-9_-]{1,128}$/.test(parent) && typeof view.setParent === "function") {
      view.setParent(parent);
    }
    var builder = new google.picker.PickerBuilder()
      .addView(view)
      .enableFeature(google.picker.Feature.MULTISELECT_ENABLED)
      .enableFeature(google.picker.Feature.SUPPORT_DRIVES)
      .setOAuthToken(cfg.access_token)
      .setDeveloperKey(cfg.api_key)
      .setAppId(String(cfg.app_id))
      .setTitle("Choose files and folders your assistants can use")
      .setCallback(function (data) {
        if (!data || data.action !== google.picker.Action.PICKED) return;
        grantPicked(data.docs || []);
      });
    if (builder.setOrigin) {
      builder.setOrigin(window.location.protocol + "//" + window.location.host);
    }
    builder.build().setVisible(true);
  }

  function pickRequestId() {
    var requestId = pick.getAttribute("data-request") || "";
    return /^[A-Za-z0-9_-]{22,64}$/.test(requestId) ? requestId : "";
  }

  function openFullPage() {
    // A real form post, so the browser follows the server's redirect to Google.
    var csrf = document.querySelector('meta[name="csrf"]');
    var fields = {
      csrf: csrf ? csrf.getAttribute("content") || "" : "",
      next: safeBrowsePath(pick.getAttribute("data-next")),
      request: pickRequestId()
    };
    var form = document.createElement("form");
    form.method = "post";
    form.action = "/picker/redirect";
    form.hidden = true;
    Object.keys(fields).forEach(function (key) {
      var input = document.createElement("input");
      input.type = "hidden";
      input.name = key;
      input.value = fields[key];
      form.appendChild(input);
    });
    document.body.appendChild(form);
    form.submit();
  }

  function openInPage() {
    var note = document.getElementById("pick-error");
    if (note) note.hidden = true;
    var button = pick;
    button.disabled = true;
    fetch("/picker/session", { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) throw new Error("session");
        return response.json();
      })
      .then(function (cfg) { return loadPicker().then(function () { return cfg; }); })
      .then(openPicker)
      .catch(function () { if (note) note.hidden = false; })
      .then(function () { button.disabled = false; });
  }

  // One listener for the page, so rows that live search draws in later work too.
  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("#pick-drive, [data-pick]");
    if (!button || button.disabled) return;
    pick = button;
    if (fullPageFirst()) { openFullPage(); return; }
    openInPage();
  });
  window.__pickReady = true;
  // The note's two buttons act for the pick button used last (the first one, before any).
  Array.prototype.forEach.call(document.querySelectorAll("[data-fullpage-pick]"), function (button) {
    button.addEventListener("click", function () {
      // Back to the default: the pick buttons use the full page again on this device.
      savePickerPref("");
      openFullPage();
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-inpage-pick]"), function (button) {
    button.addEventListener("click", function () {
      if (ios) {
        savePickerPref("inpage");
        preferInPage = true;
        showNotes();
      }
      openInPage();
    });
  });
})();

// Sharing: Change opens the item's panel in the row below, without a page load.
// Without JS the same link loads ?edit=<id>, which renders that panel open.
(function () {
  document.addEventListener("click", function (event) {
    var link = event.target.closest("[data-edit-toggle]");
    if (!link) return;
    var panel = document.getElementById(link.getAttribute("data-edit-toggle"));
    if (!panel) return;
    event.preventDefault();
    var opening = panel.hidden;
    panel.hidden = !opening;
    var opener = document.querySelector('[aria-controls="' + CSS.escape(panel.id) + '"]');
    if (opener) opener.setAttribute("aria-expanded", opening ? "true" : "false");
    if (opening) {
      // Two lookups: a selector list matches in document order, so it would pick the hidden csrf field.
      var first = panel.querySelector("input:checked") || panel.querySelector("input:not([type=hidden])");
      if (first) first.focus();
    } else if (opener) {
      opener.focus();
    }
  });
})();

// Files sent to a paired person (Sharing → Shared with me). Vercel refuses request and
// response bodies over 4.5 MB, so a file goes up, and comes back down, in pieces of at
// most 4 MB. When the server hands out presigned Blob URLs ("direct"), the browser moves
// each piece to and from Vercel Blob itself; the server still decides who may do what.
// Such a piece is encrypted here first, with the file's key from the server, so Blob
// holds only ciphertext. If this browser cannot encrypt, or Blob cannot be reached, the
// send goes through the server, which encrypts it. Without JavaScript the plain form
// still sends files up to 4 MB.
(function () {
  var subtle = window.crypto && window.crypto.subtle;
  var canSeal = !!(subtle && window.TextEncoder && window.Blob && Blob.prototype.arrayBuffer);

  function importKey(base64) {
    var raw = Uint8Array.from(atob(base64), function (c) { return c.charCodeAt(0); });
    return subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
  }

  // A stored piece is 0x01 | 12-byte nonce | AES-GCM(piece), with the piece's pathname
  // as associated data (drop_storage.BlobParts): it opens only as that piece of that file.
  function seal(key, path, piece) {
    var nonce = window.crypto.getRandomValues(new Uint8Array(12));
    return piece.arrayBuffer().then(function (plain) {
      var how = { name: "AES-GCM", iv: nonce, additionalData: new TextEncoder().encode(path) };
      return subtle.encrypt(how, key, plain);
    }).then(function (sealed) {
      return new Blob([new Uint8Array([1]), nonce, sealed], { type: "application/octet-stream" });
    });
  }

  function unseal(key, path, piece) {
    var unreadable = function () { throw new Error("The file could not be read. Ask for it to be sent again."); };
    return piece.arrayBuffer().then(function (stored) {
      var bytes = new Uint8Array(stored);
      if (bytes.length < 29 || bytes[0] !== 1) return unreadable();
      var how = { name: "AES-GCM", iv: bytes.subarray(1, 13), additionalData: new TextEncoder().encode(path) };
      return subtle.decrypt(how, key, bytes.subarray(13)).then(
        function (plain) { return new Blob([plain]); },
        unreadable
      );
    });
  }

  function fail(response) {
    return response.json().then(
      function (body) { throw new Error((body && body.message) || "Something went wrong. Try again."); },
      function () { throw new Error("Something went wrong (" + response.status + "). Reload the page and try again."); }
    );
  }

  function post(url, body) {
    return fetch(url, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    }).then(function (response) { return response.ok ? response.json() : fail(response); });
  }

  // Blob could not be reached (network or CORS): send through the server route instead.
  function blobError(cause) {
    var err = new Error("The file could not be sent. Try again.");
    err.blob = true;
    err.cause = cause;
    return err;
  }

  // Blob refused the signed URL (403: expired, or refused): start the send again, so
  // the server checks it again and signs new URLs.
  function refusedError(status) {
    var err = new Error("The upload link was refused (" + status + "). Try sending the file again.");
    err.restart = true;
    return err;
  }

  // One retry for a dropped connection; a refusal is final.
  function retried(send) {
    return send().catch(function (err) { if (err instanceof TypeError) return send(); throw err; });
  }

  var form = document.querySelector("form[data-drop-send]");
  if (form && window.fetch && window.FormData) {
    var status = form.querySelector("[data-drop-status]");
    var button = form.querySelector("button[type=submit]");
    var say = function (text) { if (status) status.textContent = text; };

    var sendFile = function (file, csrf, direct) {
      var start = new FormData();
      start.append("csrf", csrf);
      start.append("to", form.elements.to.value);
      start.append("name", file.name);
      start.append("type", file.type || "application/octet-stream");
      start.append("size", String(file.size));
      if (!direct) start.append("direct", "0");
      say("Starting…");
      return post("/shared/send/start", start).then(function (begun) {
        var base = "/shared/send/" + encodeURIComponent(begun.upload_id);
        var slice = function (n) { return file.slice(n * begun.piece_bytes, (n + 1) * begun.piece_bytes); };
        var key = begun.direct ? importKey(begun.key) : null;
        var putPiece = function (n) {
          if (begun.direct) {
            var signed = begun.direct[n];
            return key.then(function (k) { return seal(k, signed.path, slice(n)); }).then(function (sealed) {
              return retried(function () {
                return fetch(signed.url, {
                  method: "PUT",
                  body: sealed,
                  headers: signed.headers || {},
                  credentials: "omit",
                  referrerPolicy: "no-referrer",
                });
              });
            }).then(
              function (response) {
                if (response.status === 403) throw refusedError(response.status);
                if (!response.ok) throw blobError(response.status);
              },
              function (err) { throw blobError(err); }
            );
          }
          var body = new FormData();
          body.append("csrf", csrf);
          body.append("piece", slice(n), "piece");
          return retried(function () { return post(base + "/piece/" + n, body); });
        };
        var next = function (n) {
          if (n >= begun.pieces) return Promise.resolve();
          say("Sending… " + Math.round((n / begun.pieces) * 100) + "%");
          return putPiece(n).then(function () { return next(n + 1); });
        };
        return next(0).then(function () {
          var done = new FormData();
          done.append("csrf", csrf);
          say("Finishing…");
          return post(base + "/finish", done);
        });
      });
    };

    form.addEventListener("submit", function (event) {
      var file = form.elements.file.files[0];
      if (!file) return;
      event.preventDefault();
      var max = parseInt(form.getAttribute("data-drop-max"), 10) || 0;
      if (max && file.size > max) {
        say("That file is larger than " + Math.floor(max / 1048576) + " MB.");
        return;
      }
      var csrf = form.elements.csrf.value;
      button.disabled = true;
      var fallback = function (err) {
        if (err && err.blob) return sendFile(file, csrf, false);
        throw err;
      };
      sendFile(file, csrf, canSeal)
        .catch(function (err) {
          // Once: a second refusal is shown, not retried.
          if (err && err.restart) return sendFile(file, csrf, canSeal).catch(fallback);
          return fallback(err);
        })
        .then(function () { window.location.assign("/sharing?tab=with-me"); })
        .catch(function (err) {
          button.disabled = false;
          say(err && err.message ? err.message : "The file could not be sent. Try again.");
        });
    });
  }

  // One piece: ask this app where to fetch it (a short-lived Blob URL and the key that
  // opens it, or its own route), then fetch it. A Blob URL that cannot be reached, a
  // piece that does not open (cut short on the way, say), or a browser that cannot
  // decrypt falls back to the app's route, which reads the piece from Blob itself and
  // decrypts it; a piece that was really changed does not open there either.
  function fetchPiece(id, n) {
    var own = "/drops/" + id + "/piece/" + n;
    var get = function (url, direct) {
      var how = direct ? { credentials: "omit", referrerPolicy: "no-referrer" } : { credentials: "same-origin" };
      return fetch(url, how)
        .then(function (response) { return response.ok ? response.blob() : fail(response); });
    };
    return fetch(own + "/url", { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (response) { return response.ok ? response.json() : fail(response); })
      .then(function (where) {
        if (!where.direct || (where.key && !canSeal)) return get(own, false);
        return get(where.url, true).then(
          function (stored) {
            if (!where.key) return stored;
            return importKey(where.key)
              .then(function (k) { return unseal(k, where.path, stored); })
              .catch(function () { return get(own, false); });
          },
          // Out of reach, or refused (the link ran out): the app's route still serves it.
          function () { return get(own, false); }
        );
      });
  }

  document.addEventListener("click", function (event) {
    var link = event.target.closest("a[data-drop-download]");
    if (!link || !window.fetch || !window.Blob || !window.URL) return;
    var pieces = parseInt(link.getAttribute("data-drop-pieces"), 10) || 1;
    // A small file the app encrypted is fine through the plain link.
    if (pieces <= 1 && !link.hasAttribute("data-drop-direct")) return;
    event.preventDefault();
    if (link.getAttribute("aria-busy") === "true") return;
    var id = encodeURIComponent(link.getAttribute("data-drop-download"));
    var label = link.textContent;
    var parts = [];
    link.setAttribute("aria-busy", "true");
    var next = function (n) {
      if (n >= pieces) return Promise.resolve();
      link.textContent = "Downloading… " + Math.round((n / pieces) * 100) + "%";
      return fetchPiece(id, n).then(function (blob) { parts.push(blob); return next(n + 1); });
    };
    next(0)
      .then(function () {
        var url = URL.createObjectURL(new Blob(parts, { type: "application/octet-stream" }));
        var a = document.createElement("a");
        a.href = url;
        a.download = link.getAttribute("data-drop-name") || "file";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 60000);
      })
      .catch(function (err) {
        window.alert(err && err.message ? err.message : "The file could not be downloaded.");
      })
      .then(function () {
        link.textContent = label;
        link.removeAttribute("aria-busy");
      });
  });
})();

// Tick several items and act on them together (Files, Allowed; Files, Google Drive;
// Sharing, Shared by me; Inbox and Requests; markup in _batch.html). Without JavaScript the bar is a plain
// form that is always shown. Here it appears once something is ticked, each button counts
// the ticked items it would change, and anything that takes access away asks first.
(function () {
  // Live search draws a new list (and bar) into the page: it calls this again for them.
  function initBatch(root) {
    Array.prototype.forEach.call(root.querySelectorAll("form[data-batch]"), setUp);
  }
  window.__initBatch = initBatch;
  // One listener each for the page, not one per bar, so redrawn bars don't pile them up.
  document.addEventListener("change", function (event) {
    var t = event.target;
    if (!t || !t.classList || !t.classList.contains("batch-check") || !t.getAttribute("form")) return;
    var form = document.getElementById(t.getAttribute("form"));
    if (form && form.__batchUpdate) form.__batchUpdate();
  });
  // Back from the next page: the browser may restore ticks and disabled boxes.
  window.addEventListener("pageshow", function () {
    Array.prototype.forEach.call(document.querySelectorAll("form[data-batch]"), function (form) {
      if (form.__batchReset) form.__batchReset();
    });
  });

  function setUp(form) {
    if (form.__batchReady) return;
    form.__batchReady = true;
    var id = form.id;
    var noun = form.getAttribute("data-batch") || "item";
    function items(n) { return n + " " + noun + (n === 1 ? "" : "s"); }
    var all = document.querySelector('[data-batch-all="' + id + '"]');
    var count = form.querySelector("[data-batch-count]");
    var clear = form.querySelector("[data-batch-clear]");
    var buttons = form.querySelectorAll("button[name=action]");
    function boxes() { return document.querySelectorAll('input.batch-check[form="' + id + '"]'); }
    function ticked() { return Array.prototype.filter.call(boxes(), function (b) { return b.checked; }); }
    function applies(button, box) {
      var needs = button.getAttribute("data-batch-needs");
      if (!needs) return true;
      var row = box.closest("[data-row]");
      return !!(row && row.matches(needs));
    }

    function update() {
      var on = ticked();
      var total = boxes().length;
      form.hidden = on.length === 0;
      if (count) count.textContent = items(on.length) + " selected";
      if (clear) clear.hidden = on.length === 0;
      if (all) {
        all.checked = on.length > 0 && on.length === total;
        all.indeterminate = on.length > 0 && on.length < total;
      }
      Array.prototype.forEach.call(boxes(), function (b) {
        var row = b.closest("[data-row]");
        if (row) row.classList.toggle("ticked", b.checked);
      });
      Array.prototype.forEach.call(buttons, function (button) {
        var n = on.filter(function (b) { return applies(button, b); }).length;
        var label = button.querySelector("[data-batch-n]");
        if (label) label.textContent = n ? " " + n : "";
        button.disabled = n === 0;
      });
    }

    if (all) {
      all.hidden = false;
      all.addEventListener("change", function () {
        Array.prototype.forEach.call(boxes(), function (b) { b.checked = all.checked; });
        update();
      });
    }
    Array.prototype.forEach.call(document.querySelectorAll("[data-batch-reveal]"), function (el) {
      if (el.querySelector('[data-batch-all="' + id + '"]')) el.hidden = false;
    });
    form.__batchUpdate = update;
    if (clear) {
      clear.addEventListener("click", function () {
        Array.prototype.forEach.call(boxes(), function (b) { b.checked = false; });
        update();
        var first = boxes()[0];
        if (first) first.focus();
      });
    }

    form.addEventListener("submit", function (event) {
      var button = event.submitter;
      if (!button || button.name !== "action") return;
      event.preventDefault();
      var chosen = ticked().filter(function (b) { return applies(button, b); });
      if (!chosen.length) return;
      var ask = button.getAttribute("data-batch-ask");
      var go = function () {
        // Only the items this action applies to are sent; the others stay ticked.
        ticked().forEach(function (b) { if (chosen.indexOf(b) === -1) b.disabled = true; });
        var hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "action";
        hidden.value = button.value;
        form.appendChild(hidden);
        Array.prototype.forEach.call(buttons, function (b) { b.disabled = true; });
        form.submit();
      };
      if (!ask || !window.__askConfirm) { go(); return; }
      var names = chosen.map(function (b) { return "“" + b.getAttribute("data-name") + "”"; });
      var list = names.length > 6 ? names.slice(0, 5).join(", ") + " and " + (names.length - 5) + " more" : names.join(", ");
      var message = ask.replace("{n}", items(chosen.length)) + " " + list + ".";
      var note = button.getAttribute("data-batch-note");
      if (note) message += " " + note;
      // An item that is on the list itself and also inside a folder that stays on the list
      // loses only its own entry, so it is still reachable. Say so, unless that folder is
      // being removed in the same go. Where the bar keeps items out of their folder (Files),
      // an item reached only through a folder is cut off, and a second go does the same
      // for the ones named here.
      var warn = button.getAttribute("data-batch-warn");
      if (warn) {
        var attr = warn === "shared" ? "data-shared-by" : "data-covered-by";
        var state = warn === "shared" ? "data-share" : "data-access";
        var keepsOut = !!form.querySelector("input[name=keep_out]");
        var again = warn === "shared" ? "Stop sharing" : "Remove";
        var going = chosen.map(function (b) { return b.getAttribute("data-name"); });
        var still = chosen.filter(function (b) {
          var folder = b.getAttribute(attr);
          var row = b.closest("[data-row]");
          if (keepsOut && row && row.getAttribute(state) !== "on") return false;
          return folder && going.indexOf(folder) === -1;
        });
        if (still.length === 1) {
          var f = still[0].getAttribute(attr);
          message += " “" + still[0].getAttribute("data-name") + "” will still be " +
            (warn === "shared" ? "readable" : "available") + " because “" + f + "” " +
            (warn === "shared" ? "stays shared" : "stays allowed") + ". " +
            (keepsOut ? "Choose " + again + " on it again to keep it out of “" + f + "”."
              : "Include “" + f + "” too to cut it off.");
        } else if (still.length > 1) {
          message += " " + still.length + " of these will still be " +
            (warn === "shared" ? "readable through folders that stay shared." : "available through folders that stay allowed.") +
            (keepsOut ? " Choose " + again + " on them again to keep them out." : "");
        }
      }
      form.setAttribute("data-confirm", message);
      form.setAttribute("data-confirm-action", button.textContent.replace(/\s+/g, " ").trim());
      form.toggleAttribute("data-confirm-danger", button.classList.contains("danger"));
      var answer = window.__askConfirm(form);
      // The dialog has read these already. Left on the form, confirm.js would see
      // data-confirm on this same submit event and ask a second time.
      ["data-confirm", "data-confirm-action", "data-confirm-danger"].forEach(function (a) { form.removeAttribute(a); });
      answer.then(function (yes) { if (yes) go(); else button.focus(); });
    });

    form.__batchReset = function () {
      Array.prototype.forEach.call(boxes(), function (b) { b.disabled = false; });
      update();
    };
    update();
  }

  initBatch(document);
})();

// ---- Live search ------------------------------------------------------------------
// A search form marked data-live-search shows results while you type. After a pause
// (data-live-delay, in ms) the same GET the form would send is fetched in the background
// and only the page's [data-live-region] parts (results, Clear links) are swapped in, so
// the box keeps focus, the caret and a phone's keyboard. data-live-min is the shortest
// text searched while typing. Enter and a changed filter search at once; on a touch
// screen Enter also closes the keyboard so the results can be seen. Escape clears.
// Without JavaScript, or when the answer is not the page expected, the form submits as
// a normal page load.
(function () {
  if (!window.fetch || !window.DOMParser || !window.URLSearchParams || !window.FormData ||
      !window.history || !history.replaceState) return;
  var touch = !!(window.matchMedia && window.matchMedia("(pointer: coarse)").matches);

  function say(message) { if (window.__announce) window.__announce("ok", message); }

  Array.prototype.forEach.call(document.querySelectorAll("form[data-live-search]"), function (form) {
    var input = form.querySelector('input[type="search"]');
    if (!input) return;
    var action = new URL(form.getAttribute("action") || location.pathname, location.href);
    // Only on the page the form searches. From another page a search opens that page.
    if (action.origin !== location.origin || action.pathname !== location.pathname) return;
    if (!document.querySelector("[data-live-region]")) return;
    var delay = parseInt(form.getAttribute("data-live-delay"), 10) || 300;
    var min = parseInt(form.getAttribute("data-live-min"), 10) || 1;
    var timer = null, controller = null, seq = 0;
    var last = urlFor();
    form.classList.add("live");

    // The URL the form itself would load: every field, in order, as a plain GET sends it.
    function urlFor() {
      var params = new URLSearchParams();
      new FormData(form).forEach(function (value, key) {
        if (typeof value === "string") params.append(key, key === input.name ? value.trim() : value);
      });
      return action.pathname + "?" + params.toString();
    }

    function setBusy(on) {
      form.classList.toggle("searching", on);
      Array.prototype.forEach.call(document.querySelectorAll("[data-live-region]"), function (r) {
        if (on) r.setAttribute("aria-busy", "true");
        else r.removeAttribute("aria-busy");
      });
    }

    // The old results dimmed, with a line under the search box saying why.
    function stale(on) {
      Array.prototype.forEach.call(document.querySelectorAll("[data-live-region]"), function (r) {
        r.classList.toggle("live-stale", on);
      });
      var note = form.querySelector(".live-failed");
      if (on && !note) {
        note = document.createElement("p");
        note.className = "live-failed";
        note.textContent = "Results didn’t update. Press Enter to search again.";
        form.appendChild(note);
      } else if (!on && note) {
        note.remove();
      }
    }

    function summary(q, regions) {
      if (!q) return "Search cleared.";
      var n = 0;
      regions.forEach(function (r) { n += r.querySelectorAll("li.file, tbody > tr").length; });
      if (!n) return "No matches for “" + q + "”.";
      return n + (n === 1 ? " match." : " matches.");
    }

    // explicit: Enter, the Search button or a changed filter. Those always search, and
    // load the page the plain way if the background search fails.
    function run(explicit, closeKeyboard) {
      window.clearTimeout(timer);
      if (closeKeyboard) input.blur();
      var q = input.value.trim();
      if (!explicit && q.length < min && (q || min > 1)) return;
      var url = urlFor();
      if (url === last) return;
      last = url;
      if (controller) controller.abort();
      controller = window.AbortController ? new AbortController() : null;
      var mine = ++seq;
      setBusy(true);
      fetch(url, {
        headers: { Accept: "text/html" },
        credentials: "same-origin",
        signal: controller ? controller.signal : undefined
      })
        .then(function (response) {
          var landed = new URL(response.url || url, location.href);
          // Sent somewhere else (the sign-in page once the session has ended): go there,
          // so the person sees why nothing matched instead of the old list.
          if (response.ok && landed.pathname !== location.pathname) {
            var moved = new Error("moved");
            moved.moved = true;
            throw moved;
          }
          if (!response.ok) throw new Error("page");
          return response.text();
        })
        .then(function (html) {
          if (mine !== seq) return;
          var doc = new DOMParser().parseFromString(html, "text/html");
          var olds = Array.prototype.slice.call(document.querySelectorAll("[data-live-region]"));
          var fresh = olds.map(function (old) {
            var el = old.id && doc.getElementById(old.id);
            if (!el || !el.hasAttribute("data-live-region")) throw new Error("page");
            return el;
          });
          // Pick again buttons need Google's picker, which is only set up on page load.
          if (!window.__pickReady && fresh.some(function (el) { return el.querySelector("[data-pick]"); })) {
            throw new Error("page");
          }
          var placed = olds.map(function (old, i) {
            var el = document.importNode(fresh[i], true);
            old.replaceWith(el);
            return el;
          });
          stale(false);
          history.replaceState(history.state, "", url);
          if (doc.title) document.title = doc.title;
          if (window.__localTimes) window.__localTimes();
          if (window.__initBatch) placed.forEach(function (el) { window.__initBatch(el); });
          if (window.__fileFilter) placed.forEach(function (el) { window.__fileFilter(el); });
          say(summary(q, placed));
        })
        .catch(function (error) {
          if (mine !== seq || (error && error.name === "AbortError")) return;
          last = null;
          if (explicit || (error && error.moved)) location.assign(url);
          // A search while typing that failed (too many searches, a server error) leaves
          // the old results up: say so, in words and on the page, so they aren't taken
          // for the new ones.
          else {
            stale(true);
            say("Results didn’t update. Press Enter to search again.");
          }
        })
        .then(function () { if (mine === seq) setBusy(false); });
    }

    input.addEventListener("input", function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(function () { run(false, false); }, delay);
    });
    input.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        run(true, touch);
      } else if (event.key === "Escape" && input.value) {
        event.preventDefault();
        event.stopPropagation();
        input.value = "";
        run(true, false);
      }
    });
    form.addEventListener("change", function (event) {
      if (event.target !== input) run(true, false);
    });
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      run(true, touch);
    });
    // Back to this page from the next one: the browser may restore an older box value.
    window.addEventListener("pageshow", function () { last = urlFor(); });
  });
})();

// ---- Loading skeletons ---------------------------------------------------------------
// Every page is drawn on the server, so between a click and the next page the browser
// shows the old one, frozen; a page that reads Drive, Notion, OneDrive or X can take a
// second or two. If the next page has not arrived after a short wait (quick answers show
// no flash at all), <main> is swapped for a skeleton shaped like the page being opened:
// the same title, the same tabs (with the chosen one already marked) and grey bars where
// the rows and cards will be, so nothing jumps when the page lands. The header and the
// clicked nav item update at once. Back to this page from the browser's cache, the real
// content comes back. Downloads, exports and pages on other sites are never touched.
(function () {
  var main = document.getElementById("main");
  // Dashboard pages only (they carry #site-nav): a signed-out visitor going from a guide to
  // the home page must not see a skeleton of the Overview.
  if (!main || !window.URL || !document.getElementById("site-nav")) return;
  var WAIT = 120;
  var PAGE = /^\/(?:$|overview$|inbox$|files$|connections$|requests(?:\/[^/.]+)?$|sharing$|shared\/(?:browse|search)$|keys\/[^/.]+$|activity$|tasks$|handoffs$|settings$|admin$|device$|orgs(?:$|\/invite\/[^/.]+$|\/[^/.]+(?:$|\/activity$|\/you$|\/settings$|\/people\/[^/.]+$))|terminal(?:$|\/roles(?:\/[^/.]+)?$|\/activity$|\/sessions\/[^/.]+$))/;
  var TITLES = {
    "/": "Overview", "/overview": "Overview", "/inbox": "Inbox", "/files": "Files", "/connections": "Connections",
    "/files?tab=vault": "Vault", "/activity?tab=mailbox": "Mailbox", "/requests": "Requests", "/sharing": "Sharing", "/activity": "Activity", "/tasks": "Tasks", "/handoffs": "Handoffs",
    "/settings": "Settings", "/admin": "People", "/orgs": "Organizations", "/terminal": "Terminal",
    "/terminal/roles": "Terminal roles", "/terminal/activity": "Terminal activity",
    "/device": "Connect a terminal"
  };
  var timer = null, saved = null, savedNav = null;

  function el(tag, cls, parent) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (parent) parent.appendChild(node);
    return node;
  }
  function bar(parent, cls, width) {
    var b = el("span", "sk " + cls, parent);
    if (width) b.style.width = width;
    return b;
  }
  // Widths vary row to row so the skeleton reads as a list, not a striped block.
  var WIDTHS = ["46%", "62%", "38%", "55%", "70%", "42%", "58%", "34%", "50%", "66%"];

  var BLOCKS = {
    // A line or two of intro text under the title.
    text: function (box, n) {
      var wrap = el("div", "sk-lines", box);
      for (var i = 0; i < n; i++) bar(wrap, "sk-text", i === n - 1 ? "48%" : "88%");
    },
    h2: function (box) { bar(el("div", "sk-h2-row", box), "sk-h2", "30%"); },
    // In-page section links (Connections): a row of short bars over a rule.
    links: function (box, n) {
      var row = el("div", "sk-links", box);
      for (var i = 0; i < n; i++) bar(row, "sk-meta", "72px");
    },
    search: function (box) { bar(el("div", "sk-search-row", box), "sk-search"); },
    // Files, Notion, OneDrive, X and Shared with me listings: the real .files/.file rows.
    rows: function (box, n) {
      var ul = el("ul", "files sk-files", box);
      for (var i = 0; i < n; i++) {
        var li = el("li", "file", ul);
        var name = el("div", "sk-name", li);
        bar(name, "sk-icon");
        bar(name, "sk-text", WIDTHS[i % WIDTHS.length]);
        bar(el("div", "file-meta", li), "sk-meta", "64px");
        bar(el("div", "file-actions", li), "sk-btn");
      }
    },
    // Requests, Activity, Allowed, People, Terminal: the bordered table lists.
    table: function (box, n) {
      var list = el("div", "sk-table", box);
      for (var i = 0; i < n; i++) {
        var row = el("div", "sk-tr", list);
        bar(row, "sk-text", WIDTHS[(i + 3) % WIDTHS.length]);
        bar(row, "sk-meta", "18%");
        bar(row, "sk-meta sk-end", "12%");
      }
    },
    card: function (box, n) {
      var card = el("div", "card sk-card", box);
      bar(card, "sk-h", "40%");
      var lines = ["92%", "84%", "88%", "76%"];
      for (var i = 0; i < n; i++) bar(card, "sk-text", i === n - 1 ? "52%" : lines[i % lines.length]);
    },
    grid: function (box, n) {
      var grid = el("div", "grid sk-grid", box);
      for (var i = 0; i < n; i++) {
        var card = el("div", "card sk-card", grid);
        bar(card, "sk-h", "55%");
        bar(card, "sk-text", "80%");
        bar(card, "sk-text", "45%");
      }
    },
    stats: function (box, n) {
      var grid = el("div", "grid stats sk-grid", box);
      for (var i = 0; i < n; i++) {
        var card = el("div", "card stat sk-card", grid);
        bar(card, "sk-text", "50%");
        bar(card, "sk-num");
      }
    },
    // Inbox: the list of items beside the open one, in the real .inbox panes.
    inbox: function (box, n) {
      var wrap = el("div", "inbox sk-panes", box);
      var list = el("div", "inbox-list", wrap);
      for (var i = 0; i < n; i++) {
        var row = el("div", "sk-inbox-row", list);
        bar(row, "sk-text", WIDTHS[i % WIDTHS.length]);
        bar(row, "sk-meta", "40%");
      }
      BLOCKS.detail(el("div", "inbox-item", wrap));
    },
    // The open item of a list (Inbox): a heading, a few lines and a button.
    detail: function (box) {
      bar(box, "sk-h", "50%");
      bar(box, "sk-meta", "30%");
      ["92%", "86%", "70%"].forEach(function (w) { bar(box, "sk-text", w); });
      bar(box, "sk-btn sk-gap");
    }
  };

  // What the page at this address looks like, as [block, count] pairs below its tabs.
  function shapeOf(url) {
    var p = url.pathname, tab = url.searchParams.get("tab") || "";
    if (p === "/" || p === "/overview") return [["card", 2], ["card", 8], ["stats", 4]];
    if (p === "/inbox") return [["text", 1], ["inbox", 6]];
    if (p === "/files") {
      if (tab === "allowed") return [["text", 1], ["search", 1], ["table", 7]];
      return [["text", 2], ["search", 1], ["rows", 8]];
    }
    if (p === "/connections") return [["text", 2], ["links", 3], ["h2", 1], ["text", 2], ["grid", 2], ["h2", 1], ["text", 2], ["card", 3]];
    if (p === "/sharing") {
      if (tab === "with-me") return [["text", 3], ["search", 1], ["rows", 5]];
      return [["text", 3], ["table", 5]];
    }
    if (p.indexOf("/shared/") === 0) return [["text", 1], ["rows", 7]];
    if (p.indexOf("/keys/") === 0) return [["text", 2], ["h2", 1], ["table", 2], ["h2", 1], ["card", 3], ["h2", 1], ["table", 5]];
    if (p === "/tasks" || p === "/handoffs") return [["text", 1], ["table", 5]];
    if (p === "/activity") return [["text", 1], ["table", 9]];
    if (p === "/settings") return [["card", 3], ["card", 3], ["card", 2]];
    if (/^\/orgs\/.+\/activity$/.test(p)) return [["text", 2], ["table", 9]];
    if (p.indexOf("/orgs") === 0) return [["text", 2], ["card", 6], ["card", 3]];
    if (p === "/admin") return [["card", 2], ["table", 6]];
    if (p === "/terminal") return [["card", 3], ["table", 4]];
    if (p.indexOf("/terminal/") === 0 || p === "/device") return [["text", 1], ["card", 3], ["table", 5]];
    if (p.indexOf("/requests/") === 0) return [["card", 4], ["card", 2]];
    return [["text", 1], ["table", 6]];
  }

  function eligible(url) {
    return url.origin === location.origin && PAGE.test(url.pathname) &&
      !(url.pathname === location.pathname && url.search === location.search && url.hash);
  }

  // Header: the item for the page being opened is marked now, not when it arrives.
  function markNav(url) {
    var nav = document.getElementById("site-nav");
    if (!nav) return;
    nav.classList.remove("open");
    var toggle = document.querySelector(".nav-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", "false");
    var best = null, items = ":scope > a[href]";
    Array.prototype.forEach.call(nav.querySelectorAll(items), function (a) {
      var to = new URL(a.href), path = to.pathname;
      // Vault and Mailbox have an address inside another page (?tab=).
      if (to.search) { if (path === url.pathname && to.search === url.search) best = a; return; }
      var hit = path === "/" ? url.pathname === "/" : url.pathname.indexOf(path) === 0 ||
        (path === "/sharing" && url.pathname.indexOf("/shared/") === 0) ||
        (path === "/terminal" && url.pathname === "/device");
      if (hit) best = a;
    });
    if (!best) return;
    savedNav = [];
    Array.prototype.forEach.call(nav.querySelectorAll(items), function (a) {
      savedNav.push([a, a.className, a.getAttribute("aria-current")]);
      var on = a === best;
      a.classList.toggle("on", on);
      if (on) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
  }

  function build(url) {
    var box = document.createDocumentFragment();
    var samePage = url.pathname === location.pathname;
    var h1 = main.querySelector("h1");
    var tabs = main.querySelector("nav.tabs");
    var title = TITLES[url.pathname + url.search] || TITLES[url.pathname];
    // Parts that are the same whatever the page shows (the Sharing steps, the Inbox
    // heading and filter) stay as they are.
    var kept = samePage ? Array.prototype.slice.call(main.querySelectorAll("[data-skeleton-keep]")) : [];
    var headKept = kept.some(function (n) { return h1 && n.contains(h1); });
    // A kept filter (Inbox's Unread / All) marks the choice being opened.
    function remark(copy) {
      var target = url.pathname + url.search;
      var links = copy.querySelectorAll("a[aria-current]");
      var hit = Array.prototype.filter.call(copy.querySelectorAll("a[href]"), function (a) {
        var u = new URL(a.getAttribute("href"), location.href);
        return u.pathname + u.search === target;
      })[0];
      if (!hit || !links.length) return copy;
      var how = links[0].getAttribute("aria-current");
      Array.prototype.forEach.call(links, function (a) { a.removeAttribute("aria-current"); });
      hit.setAttribute("aria-current", how);
      return copy;
    }
    if (headKept) box.appendChild(remark(kept[0].cloneNode(true)));
    else if (samePage && h1) box.appendChild(h1.cloneNode(true));
    else if (title) el("h1", "", box).textContent = title;
    else bar(el("h1", "sk-title", box), "sk-h1", "45%");
    // Same page, another tab or folder: the tabs stay, with the new one marked.
    if (samePage && tabs) {
      var copy = tabs.cloneNode(true);
      var target = url.pathname + url.search;
      var tabLinks = copy.querySelectorAll("a[href]");
      var found = null;
      Array.prototype.forEach.call(tabLinks, function (a) {
        var u = new URL(a.getAttribute("href"), location.href);
        if (u.pathname + u.search === target ||
            (!found && u.pathname === url.pathname && (u.searchParams.get("tab") || "") === (url.searchParams.get("tab") || ""))) found = a;
      });
      if (found) {
        Array.prototype.forEach.call(tabLinks, function (a) { a.removeAttribute("aria-current"); });
        found.setAttribute("aria-current", "true");
      }
      copy.removeAttribute("id");
      box.appendChild(copy);
      copy.scrollLeft = tabs.scrollLeft;
    }
    kept.slice(headKept ? 1 : 0).forEach(function (n) { box.appendChild(n.cloneNode(true)); });
    var holder = el("div", "skeleton", box);
    holder.setAttribute("aria-hidden", "true");
    shapeOf(url).forEach(function (part) {
      if (kept.length && part[0] === "text") return;
      BLOCKS[part[0]](holder, part[1]);
    });
    return box;
  }

  // A list beside its open item (Inbox): only the item pane loads, the list stays and
  // marks the row that was clicked. Used only where that pane is on screen.
  var savedPane = null;
  function showPane(link) {
    var holder = link.closest("[data-skeleton-pane]");
    var pane = holder && document.getElementById(holder.getAttribute("data-skeleton-pane"));
    if (!pane || !pane.getClientRects().length) return false;
    var rows = holder.querySelectorAll("a[aria-current]");
    savedPane = { pane: pane, nodes: Array.prototype.slice.call(pane.childNodes), current: Array.prototype.slice.call(rows) };
    Array.prototype.forEach.call(rows, function (a) { a.removeAttribute("aria-current"); });
    link.setAttribute("aria-current", "true");
    savedPane.link = link;
    pane.textContent = "";
    var sk = el("div", "skeleton", pane);
    sk.setAttribute("aria-hidden", "true");
    BLOCKS.detail(sk);
    pane.setAttribute("aria-busy", "true");
    return true;
  }

  function show(url, link) {
    if (saved || savedPane) return;
    if (link && url.pathname === location.pathname && showPane(link)) return;
    var tabs = main.querySelector("nav.tabs");
    var keepTabsInView = url.pathname === location.pathname && tabs;
    var tabsTop = keepTabsInView ? tabs.getBoundingClientRect().top : 0;
    var box = build(url);
    saved = Array.prototype.slice.call(main.childNodes);
    // The live regions for screen readers stay where they are.
    var keep = saved.filter(function (n) { return n.id === "live" || n.id === "live-alert"; });
    saved.forEach(function (n) { if (keep.indexOf(n) === -1) n.remove(); });
    main.appendChild(box);
    main.setAttribute("aria-busy", "true");
    main.classList.add("loading");
    markNav(url);
    // A tab switch keeps the tabs where they were on screen; anything else starts at the top,
    // where the new page will start, so its arrival doesn't scroll.
    if (keepTabsInView && tabsTop > 0) {
      var now = main.querySelector("nav.tabs");
      if (now) window.scrollBy(0, now.getBoundingClientRect().top - tabsTop);
    } else if (!keepTabsInView || tabsTop <= 0) {
      window.scrollTo(0, 0);
    }
  }

  function restore() {
    window.clearTimeout(timer);
    if (savedPane) {
      var sp = savedPane;
      savedPane = null;
      sp.pane.textContent = "";
      sp.nodes.forEach(function (n) { sp.pane.appendChild(n); });
      sp.pane.removeAttribute("aria-busy");
      sp.link.removeAttribute("aria-current");
      sp.current.forEach(function (a) { a.setAttribute("aria-current", "true"); });
    }
    if (!saved) return;
    var keep = [document.getElementById("live"), document.getElementById("live-alert")];
    Array.prototype.slice.call(main.childNodes).forEach(function (n) { if (keep.indexOf(n) === -1) n.remove(); });
    saved.forEach(function (n) { if (keep.indexOf(n) === -1) main.appendChild(n); });
    saved = null;
    main.removeAttribute("aria-busy");
    main.classList.remove("loading");
    (savedNav || []).forEach(function (s) {
      s[0].className = s[1];
      if (s[2]) s[0].setAttribute("aria-current", s[2]);
      else s[0].removeAttribute("aria-current");
    });
    savedNav = null;
  }

  function soon(url, link) {
    window.clearTimeout(timer);
    timer = window.setTimeout(function () { show(url, link); }, WAIT);
  }

  // Last in line (on window, bubbling), so a handler that took the click over has said so.
  window.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    var link = event.target.closest && event.target.closest("a[href]");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self") ||
        link.closest("[data-no-skeleton]")) return;
    var url = new URL(link.href, location.href);
    if (eligible(url)) soon(url, link);
  });

  // A form that loads a page: a search or filter opens its results the same way. A form
  // that saves something keeps the page and shows its button working instead.
  window.addEventListener("submit", function (event) {
    if (event.defaultPrevented) return;
    var form = event.target;
    if (!form || form.target && form.target !== "_self") return;
    var method = ((event.submitter && event.submitter.getAttribute("formmethod")) || form.getAttribute("method") || "get").toLowerCase();
    var button = event.submitter || form.querySelector("button[type=submit], button:not([type])");
    if (method === "get") {
      var url = new URL(form.getAttribute("action") || location.pathname, location.href);
      if (eligible(url)) soon(url);
      return;
    }
    if (!button) return;
    timer = window.setTimeout(function () {
      button.classList.add("is-busy");
      button.setAttribute("aria-busy", "true");
    }, WAIT);
  });

  // Back and forward (where the browser says so): the same skeleton for the page returned to.
  if (window.navigation && navigation.addEventListener) {
    navigation.addEventListener("navigate", function (event) {
      if (event.navigationType !== "traverse" || !event.destination) return;
      var url = new URL(event.destination.url);
      if (eligible(url)) soon(url);
    });
  }

  // Shown again from the back/forward cache: put the page back as it was.
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    restore();
    Array.prototype.forEach.call(document.querySelectorAll(".is-busy"), function (b) {
      b.classList.remove("is-busy");
      b.removeAttribute("aria-busy");
    });
  });
  // ---- Section links that act as tabs (Connections) ---------------------------------
  // The page holds every section, and its links are plain #anchors, so a link from
  // anywhere (/connections#assistants, #app-…, #role-card-…) still lands right. Here only
  // the section holding the anchor is shown; data-show on the wrapper does the hiding
  // (app.css), so a section that ui.js later swaps in follows along.
  (function () {
    var root = document.querySelector("[data-hash-tabs]");
    var nav = document.querySelector("[data-hash-tabs-nav]");
    if (!root || !nav) return;
    var links = nav.querySelectorAll('a[href^="#"]');
    // A tab's own id would make the browser scroll down to it (even after load, when arriving
    // from another page), hiding the heading and the tabs. With this script running, the
    // sections answer to their hash by data attribute instead, so the page stays at the top.
    Array.prototype.forEach.call(root.children, function (s) {
      if (s.tagName === "SECTION" && s.id) { s.setAttribute("data-hash-id", s.id); s.removeAttribute("id"); }
    });
    function sectionOf(id) {
      if (!id) return null;
      var tab = root.querySelector(':scope > section[data-hash-id="' + id.replace(/["\\]/g, "") + '"]');
      if (tab) return tab;
      var el = document.getElementById(id);
      while (el && el.parentNode !== root) el = el.parentNode;
      return el && el.tagName === "SECTION" ? el : null;
    }
    function show(scroll) {
      var id = decodeURIComponent((window.location.hash || "").slice(1));
      var section = sectionOf(id) || root.querySelector(":scope > section");
      if (!section) return;
      var name = section.getAttribute("data-hash-id") || section.id;
      root.setAttribute("data-show", name);
      Array.prototype.forEach.call(root.children, function (s) { s.classList.toggle("is-shown", s === section); });
      Array.prototype.forEach.call(links, function (a) {
        if (a.getAttribute("href") === "#" + name) a.setAttribute("aria-current", "true");
        else a.removeAttribute("aria-current");
      });
      if (!scroll) return;
      var target = id && document.getElementById(id);
      // A link to something inside a fold opens the fold.
      for (var fold = target; fold && fold !== root; fold = fold.parentNode) {
        if (fold.tagName === "DETAILS") fold.open = true;
      }
      // A tab keeps the page heading and the tabs in view; a deeper anchor scrolls to it.
      if (!target) window.scrollTo(0, 0);
      else target.scrollIntoView();
    }
    window.addEventListener("hashchange", function () { show(true); });
    show(true);
    if (document.readyState !== "complete") window.addEventListener("load", function () { show(true); });
  })();
  // Hours: start with the reader's own time zone. The server checks whatever is sent.
  (function () {
    var zone = window.Intl && Intl.DateTimeFormat && Intl.DateTimeFormat().resolvedOptions().timeZone;
    Array.prototype.forEach.call(document.querySelectorAll("input[data-local-zone]"), function (el) {
      if (zone) el.value = zone;
    });
  })();
  // An assistant's card saves itself: changing the access level or ticking a box posts the
  // form in the background and says so in a toast. If the server refuses, the card goes back
  // to what is saved. Without this script the card keeps its Save changes button.
  (function () {
    Array.prototype.forEach.call(document.querySelectorAll("form.role-form"), function (form) {
      if (!window.fetch || !window.FormData || !window.URLSearchParams || !window.__postForm) return;
      var actions = form.querySelector(".actions");
      if (actions) actions.hidden = true;
      var note = document.querySelector(".autosave-note");
      if (note) note.hidden = false;
      form.setAttribute("data-autosave", "");
      function values() { return new URLSearchParams(new FormData(form)).toString(); }
      function restore(saved) {
        var params = new URLSearchParams(saved);
        Array.prototype.forEach.call(form.elements, function (el) {
          if (el.type === "checkbox") el.checked = params.getAll(el.name).indexOf(el.value) !== -1;
          else if (el.tagName === "SELECT" && params.has(el.name)) el.value = params.get(el.name);
        });
      }
      var saved = values();
      var timer = null;
      var busy = false;
      var again = false;
      function save() {
        // One save at a time: a change made while one is on its way is saved after it, so
        // a refusal never rolls the card back past a newer change.
        if (busy) { again = true; return; }
        var now = values();
        if (now === saved) return;
        busy = true;
        form.setAttribute("aria-busy", "true");
        window.__postForm(form).then(function (answer) {
          if (answer.ok) saved = now;
          else restore(saved);
          window.__showFlash(answer.ok ? "ok" : "error", answer.message);
        }, function () {
          restore(saved);
          window.__showFlash("error", "Not saved: the connection dropped. Try again.");
        }).then(function () {
          busy = false;
          form.removeAttribute("aria-busy");
          if (again) { again = false; save(); }
        });
      }
      form.addEventListener("change", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(save, 350);
      });
      form.addEventListener("submit", function (event) { event.preventDefault(); save(); });
    });
  })();
})();

// ---- New things show by themselves -------------------------------------------------
// A page left open (an app on the Home Screen most of all) kept the list and the counts it
// was opened with. When a notification comes in (sw.js) or the page is looked at again, the
// page is fetched in the background: the menu's count and the icon's number are set, and on
// Inbox and Requests the [data-fresh] parts are swapped in. The open item, ticks, the scroll
// position and keyboard focus stay.
(function () {
  var nav = document.getElementById("site-nav");
  if (!nav || !window.fetch || !window.DOMParser) return;
  var LISTS = location.pathname === "/inbox" || location.pathname === "/requests";
  var GAP = 5000; // coming back to the page several times in a row asks once
  var last = Date.now();
  var asking = false;
  var again = false;
  var timer = 0;
  var drawn = {};

  function address() {
    if (!LISTS) return "/inbox?peek=1";
    var url = new URL(location.href);
    url.searchParams.set("peek", "1"); // looking is not reading: the open item isn't marked read
    return url.pathname + url.search;
  }

  // A question on screen, or a page on its way: not the moment to change what is under it.
  function busy() {
    return !!document.querySelector('dialog[open], main[aria-busy="true"], main [aria-busy="true"]');
  }

  function counts(fresh) {
    var next = fresh.getElementById("site-nav");
    [[".nav-toggle", document, fresh], ['a[href="/inbox"]', nav, next]].forEach(function (one) {
      var now = one[1].querySelector(one[0]);
      var then = one[2].querySelector(one[0]);
      if (now && then) now.innerHTML = then.innerHTML;
    });
    if (!next.hasAttribute("data-inbox-count")) return;
    nav.setAttribute("data-inbox-count", next.getAttribute("data-inbox-count"));
    window.__iconCount();
  }

  function swap(fresh) {
    var parts = [];
    Array.prototype.forEach.call(document.querySelectorAll("[data-fresh]"), function (now) {
      var name = now.getAttribute("data-fresh");
      var next = fresh.querySelector('[data-fresh="' + name + '"]');
      if (!next || drawn[name] === next.innerHTML) return;
      drawn[name] = next.innerHTML;
      parts.push([now, next.innerHTML]);
    });
    if (!parts.length) return;
    var ticked = {};
    Array.prototype.forEach.call(document.querySelectorAll(".batch-check[value]:checked"), function (b) {
      ticked[b.value] = true;
    });
    var focused = document.activeElement;
    var inside = focused && focused.closest("[data-fresh]");
    var href = focused && focused.getAttribute("href");
    var value = focused && focused.classList.contains("batch-check") && focused.getAttribute("value");
    parts.forEach(function (part) { part[0].innerHTML = part[1]; });
    Array.prototype.forEach.call(document.querySelectorAll(".batch-check[value]"), function (b) {
      if (ticked[b.value]) b.checked = true;
    });
    if (inside && !document.contains(focused)) {
      var same = Array.prototype.filter.call(inside.querySelectorAll("a[href], .batch-check[value]"), function (el) {
        return href ? el.getAttribute("href") === href : !!value && el.value === value;
      })[0];
      if (same) same.focus({ preventScroll: true });
    }
    window.__initBatch(document);
    // A bar that stayed counts the boxes that are here now.
    Array.prototype.forEach.call(document.querySelectorAll("form[data-batch]"), function (form) {
      if (form.__batchUpdate) form.__batchUpdate();
    });
    window.__localTimes();
  }

  function look() {
    window.clearTimeout(timer);
    if (asking) { again = true; return; }
    if (busy()) { timer = window.setTimeout(look, 2000); return; }
    asking = true;
    last = Date.now();
    fetch(address(), { headers: { Accept: "text/html" }, credentials: "same-origin", cache: "no-store" })
      .then(function (response) { return response.ok ? response.text() : ""; })
      .then(function (html) {
        var fresh = new DOMParser().parseFromString(html, "text/html");
        // Signed out, or an error page: leave the page as it is.
        if (!fresh.getElementById("site-nav")) return;
        if (busy()) { again = true; return; }
        counts(fresh);
        if (LISTS) swap(fresh);
      })
      .catch(function () {}) // offline: the next look tries again
      .then(function () {
        asking = false;
        if (again) { again = false; timer = window.setTimeout(look, 1000); }
      });
  }

  if (navigator.serviceWorker) {
    navigator.serviceWorker.addEventListener("message", function (event) {
      if (event.data === "inbox") look();
    });
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && Date.now() - last > GAP) look();
  });
  window.addEventListener("pageshow", function (event) { if (event.persisted) look(); });
})();

// A list or a conversation that moves while it is open: the page's [data-live] parts are
// fetched again every so many seconds, while the page is looked at, and each is drawn if it
// changed. Nothing is held open and nothing is changed by looking. What the person opened,
// where they are and what they typed stay as they were.
(function () {
  var parts = Array.prototype.map.call(document.querySelectorAll("[data-live][id]"), function (part) {
    return { el: part, drawn: part.innerHTML };
  });
  if (!parts.length || !window.fetch || !window.DOMParser) return;
  var misses = 0;
  var asking = false;
  var timer = 0;

  function every(root, selector, fn) { return Array.prototype.map.call(root.querySelectorAll(selector), fn); }

  function busy() {
    return !!document.querySelector('dialog[open], main[aria-busy="true"], main [aria-busy="true"]');
  }

  // Someone is filling in this part, or left words in it that were not sent.
  function typing(part) {
    var at = document.activeElement;
    if (at && part.contains(at) && /^(INPUT|TEXTAREA|SELECT)$/.test(at.tagName) && !at.readOnly) return true;
    return every(part, "textarea", function (box) { return box.value !== box.defaultValue; }).indexOf(true) >= 0;
  }

  // A conversation in a box of its own opens at its end, and follows it from there.
  function atEnd(box) { return box.scrollHeight - box.scrollTop - box.clientHeight < 48; }
  every(document, "[data-keep-end]", function (box) { box.scrollTop = box.scrollHeight; });

  function draw(one, next) {
    var html = next.innerHTML;
    if (html === one.drawn) return;
    var part = one.el;
    var links = "a[href], button, summary";
    var open = every(part, "details[open][id]", function (d) { return d.id; });
    var boxes = every(part, "[data-keep-end][id]", function (b) {
      return { id: b.id, top: b.scrollTop, end: atEnd(b) };
    });
    var at = part.contains(document.activeElement) ? document.activeElement : null;
    var row = at && at.closest("li[id]");
    var place = at ? Array.prototype.indexOf.call(part.querySelectorAll(links), at) : -1;
    var words = at ? at.textContent : "";
    one.drawn = html;
    part.innerHTML = html;
    open.forEach(function (id) {
      var d = document.getElementById(id);
      if (d) d.open = true;
    });
    window.__localTimes();
    boxes.forEach(function (was) {
      var box = document.getElementById(was.id);
      if (box) box.scrollTop = was.end ? box.scrollHeight : was.top;
    });
    if (!at) return;
    var scope = (row && document.getElementById(row.id)) || part;
    var same = (at.id && document.getElementById(at.id)) ||
      Array.prototype.filter.call(scope.querySelectorAll(links), function (el) {
        return el.textContent === words;
      })[0] || part.querySelectorAll(links)[place];
    if (same) same.focus({ preventScroll: true });
  }

  // The server says how often, and "0" when nothing more will come.
  function seconds() {
    return parts.reduce(function (least, one) {
      var n = Number(one.el.getAttribute("data-live")) || 0;
      return n && (!least || n < least) ? n : least;
    }, 0);
  }

  function later() {
    window.clearTimeout(timer);
    var wait = Math.max(2, seconds()) * 1000;
    if (!seconds()) return;
    // A server that does not answer is asked less and less often, up to every two minutes.
    timer = window.setTimeout(look, Math.min(wait * Math.pow(2, misses), Math.max(wait, 120000)));
  }

  // Two answers in a row that did not come: the page says that it may be out of date.
  function lost(yes) {
    every(document, "[data-live-lost]", function (note) { note.hidden = !yes; });
  }

  function look() {
    if (document.visibilityState === "hidden" || asking || !seconds()) return;
    if (busy()) { later(); return; }
    asking = true;
    var url = new URL(parts[0].el.getAttribute("data-live-url") || location.href, location.href);
    url.searchParams.set("peek", "1");
    fetch(url.pathname + url.search, { headers: { Accept: "text/html" }, credentials: "same-origin", cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("not now");
        return response.text();
      })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var nexts = parts.map(function (one) {
          var next = doc.getElementById(one.el.id);
          if (!next) throw new Error("another page"); // signed out
          return next;
        });
        misses = 0;
        lost(false);
        if (busy()) return;
        // It moved on to another step, where the rest of the page is another one too.
        var moved = parts.some(function (one, i) {
          var was = one.el.getAttribute("data-live-step");
          return was !== null && was !== nexts[i].getAttribute("data-live-step");
        });
        if (moved && !parts.some(function (one) { return typing(one.el); })) {
          location.reload();
          return;
        }
        parts.forEach(function (one, i) {
          if (typing(one.el)) return;
          draw(one, nexts[i]);
          one.el.setAttribute("data-live", nexts[i].getAttribute("data-live") || "0");
        });
      })
      .catch(function () {
        misses += 1;
        if (misses > 1) lost(true);
      })
      .then(function () {
        asking = false;
        later();
      });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") look();
  });
  later();
})();

// The bar with Stop is sticky (app.css). A phone's keyboard moves what is seen without moving
// what is sticky, so the bar is moved along with it.
(function () {
  var bar = document.querySelector("[data-keep-in-view]");
  var seen = window.visualViewport;
  if (!bar || !seen) return;
  var moved = 0;
  function follow() {
    var top = bar.getBoundingClientRect().top - moved;
    var next = Math.max(0, Math.round(seen.offsetTop - top));
    if (next === moved) return;
    moved = next;
    bar.style.transform = moved ? "translateY(" + moved + "px)" : "";
  }
  seen.addEventListener("resize", follow);
  seen.addEventListener("scroll", follow);
  window.addEventListener("scroll", follow, { passive: true });
})();

// The example handoff on the home page: Send and Change work on what the page shows, and
// nothing leaves the browser.
(function () {
  var box = document.getElementById("example-handoff");
  if (!box) return;
  var part = function (name) { return document.querySelector('[data-example="' + name + '"]'); };
  var main = part("main"), other = part("other"), state = part("state"), note = part("note");
  var values = Array.prototype.slice.call(box.querySelectorAll('[data-example="value"]'));
  // What happens once it is sent, in the order it happens (the page lists the newest first).
  var later = Array.prototype.slice.call(document.querySelectorAll('[data-example="later"]')).reverse();
  var list = document.querySelector(".mock-log ul");
  var timer = 0;
  function calm() { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; }
  var first = values.map(function (value) { return value.textContent; });
  var editing = false;

  // Each value shares its line with the one select that changes it.
  function choice(value) { return value.parentNode.querySelector("select"); }

  function edit(on) {
    editing = on;
    values.forEach(function (value) {
      value.hidden = on;
      choice(value).hidden = !on;
    });
    main.textContent = on ? "Continue" : "Send";
    other.textContent = on ? "Cancel" : "Change";
  }

  // Marks what just changed, for a moment (app.css).
  function flash(el) {
    el.classList.remove("came");
    void el.offsetWidth; // so that it starts again
    el.classList.add("came");
  }

  function status(words) {
    if (state.textContent === words) return;
    state.textContent = words;
    flash(state);
  }

  // One line of Activity comes in and pushes the others down.
  function arrive(i) {
    var row = later[i];
    row.hidden = false;
    if (i === 1) status("In progress"); // Maya accepted it
    if (!calm()) {
      flash(row);
      var none = { height: 0, paddingTop: 0, paddingBottom: 0, opacity: 0, overflow: "hidden" };
      var full = { height: getComputedStyle(row).height, overflow: "hidden" };
      row.animate([none, full], { duration: 350, easing: "ease-out" });
    }
    if (i + 1 === later.length) return;
    if (calm()) arrive(i + 1);
    else timer = window.setTimeout(arrive, 1100, i + 1);
  }

  function show(sent) {
    window.clearTimeout(timer);
    status(sent ? "Not accepted yet" : "Not sent yet");
    part("unsent").hidden = sent;
    later.forEach(function (row) { row.hidden = true; });
    note.hidden = !sent;
    main.hidden = sent;
    other.textContent = sent ? "Start again" : "Change";
  }

  // Back to what the page came with.
  function reset() {
    values.forEach(function (value, i) { value.textContent = first[i]; });
    show(false);
  }

  main.addEventListener("click", function () {
    if (!editing) {
      show(true);
      other.focus({ preventScroll: true }); // Send is gone
      // On a phone Activity is under the task: make room to see it come in.
      if (list.getBoundingClientRect().top > window.innerHeight / 2) {
        box.scrollIntoView({ behavior: calm() ? "auto" : "smooth", block: "start" });
      }
      arrive(0);
      if (window.__announce) window.__announce("ok", note.textContent);
      return;
    }
    edit(false);
    values.forEach(function (value) {
      if (value.textContent === choice(value).value) return;
      value.textContent = choice(value).value;
      flash(value);
    });
  });
  other.addEventListener("click", function () {
    if (main.hidden) return reset();
    if (editing) return edit(false);
    values.forEach(function (value) { choice(value).value = value.textContent; });
    edit(true);
    choice(values[0]).focus();
  });
})();
