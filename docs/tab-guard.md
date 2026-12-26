# Tab Guard: limits for an assistant in your own browser

**Experimental.** Tab Guard is a Chrome extension that ships with `botrbac`. It is for the case where you
have Chrome open, signed in to everything, and you tell an assistant's extension (Claude in Chrome and the
like) to do something in it. Nothing that assistant does passes the gateway or a hook, so a role's tool
patterns do not reach it. Tab Guard holds the tabs it works in to the website rules on this computer's
role.

**Nothing is limited until you add a rule.** A role with no website rules leaves the assistant as it is.
You add the sites it must stay off, or may only look at, when you want them.

| You add to the role | What happens in a tab an assistant is using |
| --- | --- |
| **Never on these sites** (`site-off/<host>`) | The tab is taken away from it there (unless it is already on its way to another page), and no request from that tab reaches the site |
| **Look only on these sites** (`site-read/<host>`, or every site) | It can read the page; what it sends, saves or deletes there is blocked, by [the kind of request](#what-it-does-not-do) |
| **Only these sites** (`site/<host>`) | It cannot leave the list, and a page on the list can load or send nothing anywhere else |

**What it is for.** Tab Guard limits what an assistant does *through the tabs it drives*: the clicks,
typing, page scripts and navigation it performs with the debugger. That is the case of an assistant that
is misled by a page it reads. It is not a wall around the assistant's extension itself; see
[What it does not do](#what-it-does-not-do), and use the Chrome policy for sites that must never be
reached.

Your own tabs are not held, with small exceptions under [What it does not do](#what-it-does-not-do):
a site's service worker, a new tab for a moment, and WebRTC in some cut-off frames. The rules apply only while an assistant holds the
tab, and stop when it lets go. A tab that a page in the assistant's tab opens (a link or form that opens a
new tab, `window.open`, a popup window) is held to the same rules for as long as the assistant holds the
first one, so a page cannot carry on in a tab of its own.

## Set it up

1. **Add the sites.** On the website, open Terminal → Tool roles, open the computer's role, and fill in
   **Assistants in the browser**. A site is a host name such as `chase.com`; it covers subdomains. Pasting
   a whole address works, the host is kept.

   ![The role page: Never on these sites, Look only on these sites](images/tab-guard-role.png)

2. **Link the extension to this computer**, once:

   ```
   botrbac tab-guard install
   ```

   It prints the folder the extension is in. Open `chrome://extensions`, turn on Developer mode, choose
   **Load unpacked** and pick that folder. Pin Tab Guard so you can see it.

   `--browser chromium`, `edge` or `brave` links another browser. `botrbac tab-guard remove` takes the
   link away; `botrbac tab-guard path` prints the folder again.

   If the role has never-sites and the Chrome policy for them is not on this computer, `tab-guard install`
   says so with the command to run. So do the extension's popup and `botrbac doctor`. See
   [What it does not do](#what-it-does-not-do) for why you want both.

That is all. The extension asks `botrbac` for the role's rules when the browser starts and every 30 seconds
after. A change on the website reaches the browser within a minute or two; `botrbac sync` and a click on
the extension's icon make it immediate.

## What you see

While an assistant is using a tab on a look-only site, the page carries a bar saying so. Here it pressed
Send; nothing went out.

![A mail page with the Look only bar; the reply was not sent](images/tab-guard-look-only.png)

A tab it takes on a site it is kept off is moved to this page, which also ends its hold on the tab and
links to the role on the website:

![Assistants are kept off this site](images/tab-guard-blocked.png)

The extension's icon shows the rules, the role they come from, and a log that stays in the browser:

![The popup: status, the role's rules, and the local log](images/tab-guard-popup.png)

Terminal → Agent activity on the website gets a row for each thing that was blocked, with the rule that blocked
it:

![Activity: An assistant tried to use a website; An assistant tried to send or change something](images/tab-guard-activity.png)

## Try it with your assistant

We have not tested Tab Guard with Claude in Chrome or any other real assistant, only with a stand-in. This
takes about five minutes and tells you whether it works with yours. Go by the popup's log, not by what the
assistant says it did.

1. Pick two sites where nothing can go wrong. On the role page put one under **Never on these sites**
   (`example.org`, say) and one that has a form under **Look only on these sites**. Run `botrbac sync`, click
   the Tab Guard icon, and check that the popup lists both.
2. Open the look-only site and ask the assistant to click something harmless on that page. While it works,
   the **Look only** bar should be on the page, and the popup's log should say "an assistant took the tab".
   **No such line means Tab Guard does not notice your assistant, and limits nothing it does.**
3. Ask it to fill in the form there and send it. Nothing should be sent, and the log should say "sending or
   changing blocked".
4. Ask it to open the never-site. The page should not open, or the tab should move to "Assistants are kept
   off this site". The log should have a line for that site.
5. Open the never-site yourself in another tab. Ask the assistant to tell you what that tab says. If it
   can, and the log has no new line, it reads pages without a debugger. Only the
   [Chrome policy](terminal-reference.md#the-chrome-policy) stops that.
6. Run `botrbac sync` and look at Terminal → Agent activity: steps 3 and 4 should each have a row.

Do it again after a big update of the assistant's extension. Take the two sites off the role when you are
done.

## What is recorded

- **Activity gets blocks only, and names the rule, not the page.** A row says "look only on mail.google.com"
  because that is the line in your role. The address of the page, what was on it and what the assistant
  tried to send are never sent to the website. Repeats of the same block in a tab are sent once a minute
  at most.
- **What an assistant did where nothing was blocked is not recorded.** Tab Guard does not see what it
  clicked or read.
- **The popup's log stays in the browser.** It has the host names and the moments a tab was taken and
  released. Nothing reads it but the popup.

## How it works

Chrome tells every extension which tabs have a debugger attached. Attaching one is how an assistant's
extension clicks, types and reads a page, so that is how Tab Guard knows a tab is in an assistant's hands.
While the role has website rules it looks every 25 milliseconds (Chrome has no event for this), and every 5
for half a second after a tab is opened, switched to, grouped or sent to a page, which is when an assistant
tends to take one. For a tab that is taken it adds Chrome request rules, and removes them half a second after
the debugger goes, so an assistant that lets go and takes the tab again at once stays held. Chrome enforces
those rules, not the page and not the assistant, and a site that is off is refused before anything of it
loads. Chrome also stops and restarts an extension's worker when it likes: the rules stay in force meanwhile,
and the restarted worker replaces them only once it has looked at the tabs itself.

While an assistant holds a tab, the rules cover every tab except the ones Tab Guard knows are yours, so a
tab that has only just opened is held before anything can load in it. Chrome then says which tab opened
it: from the assistant's tab, it stays held (it gets the look-only bar too, and the popup says where it
came from); from one of yours, or from no page at all (the address bar, a bookmark, another program), it is
let go at once, and if its first page was refused in that moment it is loaded again. Tabs a page in the
assistant's tab opened before it was taken are held too, since the page can still reach them. All of them
are let go together with the assistant's tab.

A site's service worker sends requests that belong to no tab, so a page could hand it a request to send.
While an assistant holds a tab, the service workers of the sites that tab has been on are held to the same
rules: on a look-only site they cannot send or change anything, and under **Only these sites** they cannot
reach a site that is not on the list.

Request rules never see WebRTC, the browser's calls feature, which can send data to any server. So under
**Look only** and **Only these sites** Tab Guard takes it (`RTCPeerConnection`) away from the pages in the
assistant's tabs, before their first script runs. It knows those pages by a `Server-Timing: botrbac-held`
line that Chrome adds to the site's answer in those tabs only; the page can see it. The small script that
looks for it runs in every page that loads while an assistant holds such a tab, and does nothing in yours.
From Chrome 157, Tab Guard also adds a `Connection-Allowlist` header to that answer, which has Chrome itself refuse WebRTC on that
page, in its frames and to the assistant's own scripts; it limits nothing else. A page that was already open has
neither until it is loaded again: [what gets round this](#what-it-does-not-do) is listed below. After the assistant leaves,
calls work on that page again once you reload it.

The rules come from `botrbac` on the same computer, over Chrome's native messaging: Chrome starts
`botrbac tab-guard host`, which answers with the saved role's website rules and takes the blocks for
Activity. The extension has no login of its own and talks to nothing on the network. `botrbac` writes a row
only for a rule the role really has, and at most one a minute for the same rule. Another program on the
computer that starts `botrbac tab-guard host` itself can therefore add a row saying a rule of yours
fired when it did not, once a minute; it cannot invent rules, sites or addresses.

## What it asks Chrome for, and why

Chrome shows these when the extension is loaded. None of them sends anything off the computer: the
extension talks only to `botrbac` on the same computer.

| Permission | What Tab Guard uses it for |
| --- | --- |
| `debugger` | To see which tabs have a debugger attached (`chrome.debugger.getTargets`), which is how it knows an assistant holds a tab. It never attaches a debugger itself |
| `<all_urls>` (host access), `declarativeNetRequest`, `declarativeNetRequestFeedback` | To add request rules for the tabs an assistant holds, on whatever site the role names, to note which rule blocked a request so it can be shown and recorded, and to mark the pages that lose WebRTC |
| `tabs`, `webNavigation` | To follow those tabs: where they go and which tab opened which |
| `scripting` | To put the look-only bar on a look-only page, and to take WebRTC away from pages an assistant holds |
| `nativeMessaging` | To ask `botrbac` on this computer for the role's rules and hand it the blocks for Activity |
| `storage`, `alarms` | To keep the last rules and the list of recent blocks on this computer, and to check for new rules every 30 seconds |

## Rolling it out to a team

Tab Guard is loaded unpacked on each computer (step 2 above): there is no Chrome Web Store listing and no
managed install yet. Each person needs `botrbac` logged in on their computer, then runs
`botrbac tab-guard install` and loads the folder it prints. If your company's Chrome policy turns off
Developer mode or unlisted extensions, ask whoever manages Chrome to allow this one (its ID is fixed by
the key in its `manifest.json`, so it is the same on every computer). Windows is not supported yet (see
below). For sites that must never be reached, whatever happens in the browser, use
[`botrbac chrome-policy`](terminal-reference.md#browser-extensions-sitehost) instead.

## What it does not do

Read this before relying on it. The ones that matter most:

- It has not been tested with Claude in Chrome or any other real assistant.
  [Try it with yours](#try-it-with-your-assistant).
- It only notices an assistant that uses Chrome's debugger. One that reads pages another way is not limited.
- It notices an assistant a moment after it takes a tab. An assistant that reads at once gets that page,
  even on a never-site.
- For sites that must never be read, install the [Chrome policy](terminal-reference.md#the-chrome-policy) as
  well. It has neither of those two gaps.
- Look only goes by the kind of request. A plain link that changes something is not stopped.
- On a page that was already open when the assistant took the tab, a script written to get WebRTC back can.
  Reload the page to close that.

In detail:

- **It has only been tried with a stand-in assistant.** The tests drive a tab through Chrome's debugger
  from a second extension, the way assistants' extensions are documented to. It has not been tried with
  Claude in Chrome itself, and an assistant that works without a debugger (content scripts only) is not
  noticed at all.
- **It does not limit the assistant's extension outside the tabs it drives.** An extension can also make
  requests from its own background, and run scripts in tabs it has no debugger on. Chrome does not let
  one extension limit another's own requests (tried: no rule of Tab Guard's reaches them), so an
  extension that does this is not held by look only, by the never list or by the only list, and
  nothing is recorded. For never-sites the Chrome policy closes this: with
  [`botrbac chrome-policy`](terminal-reference.md#browser-extensions-sitehost) installed, the extension's
  background read and write, its scripts in other tabs and its debugger were all refused on the site
  when tried in Chromium. Look only has no such second layer.
- **There is a gap of a few hundredths of a second** between an assistant taking a tab and the rules
  applying. Measured in Chromium on Linux: 29 milliseconds in the middle case and 45 at worst with one tab
  open, 57 and 102 with a hundred, and longer on a busy computer. In that moment requests it sends on a
  look-only site can go out, and it can read the page it took, on a never-site too: a stand-in that did
  nothing but read could do so for up to 28 milliseconds, which is enough to get the whole page. One that
  takes a tab, acts and lets go again within the gap may not be noticed at all. A tab it already holds has
  no such gap when it goes to another page. The Chrome policy has none at all, for never-sites.
- **Watching costs a little.** While the role has website rules, the whole browser used about 5% of one
  processor core with one idle tab open and 15% with a hundred in the same test, against 0 to 3% without
  rules.
- **Only these sites is strict.** A page on the list can load nothing from a site that is not: no
  pictures, fonts or scripts from elsewhere, because any of those could carry what the page shows out
  in an address. Many sites keep those on other hosts, and look broken until you add them. The popup's
  log names what was blocked.
- **WebRTC is held on pages loaded while the assistant has the tab.** There Chrome itself refuses it, for the
  page, its frames and the assistant's own scripts (tried in Chromium 157, 159 and 161: nothing reached the test's server).
  It goes by a `Connection-Allowlist` header that Tab Guard adds to the site's answer. Before
  Chrome 157 Tab Guard leaves the header out, because 153 to 156 crash the tab over it. There you have only the removal of `RTCPeerConnection`, which a script written to get it back can undo.
  What still gets through, and can send what the page shows to any server:
  - **a page that was open before the assistant took the tab, or before its role changed.** `RTCPeerConnection` is
    taken from it, but a script can borrow it from a frame that has not loaded yet, the assistant's own scripts
    still have it, and a call that was open goes on. Reload the page to end this;
  - the first page of a tab that a page opens, and a page that the site's service worker answers for itself:
    these have no header, and the page's first script can be faster than the removal;
  - a site that sends a `Connection-Allowlist` of its own that allows WebRTC. Chrome goes by the site's.

  A block here is not recorded in Activity. While an assistant holds such a tab, a frame in one of your own
  pages that is cut off from it (`sandbox`, `data:`) has no WebRTC either.
- **A site is a name.** However it is written (`chase.com.`, `CHASE.com`, `view-source:`), a name is
  matched. A server reached by its number (an IP address) could be any site, so when the role has a never
  list, assistants' tabs cannot open a public number, and when it has look-only sites they can send nothing
  to one. Numbers of this computer and of private networks (`127.0.0.1`, `192.168.…`) are left alone, so a
  site inside your own network that you name in the role can still be reached by its number. So can a site
  that also answers to a name that is not in the role.
- **Look only goes by the kind of request.** Blocked are every method but GET, HEAD and OPTIONS (POST,
  PUT, PATCH, DELETE, and WebDAV's MOVE, COPY, PROPPATCH and the like), opening a WebSocket or WebTransport
  connection (Chrome cannot tell what is sent over one from what is read, so live parts of a page may stop
  updating), and an address that names a common action as its last part or its `action=` (`/unsubscribe`,
  `/logout`, `?action=delete`, and `opt-out`, `sign-out`, `destroy`, `remove`, `approve`, `reject`,
  `confirm`, `accept`, `decline`, `vote`). A site that changes something with any other plain link (GET) is
  not stopped: an "unsubscribe" link is often a coded address that says nothing. Neither is a WebSocket the
  page had open before the assistant took the tab.
- **Your tabs that a page can reach.** A page in the assistant's tab can talk to your other tabs of the
  same site (a site's own scripts can pass messages between its tabs), and can send a tab of yours that
  opened it, if a page of yours did, to another address. Those tabs are not held, so what they send is
  not limited. This needs the page's own scripts; a link or text in an email cannot do it.
- **A site's service worker is shared with your tabs.** While an assistant holds a tab, the service
  worker of each site that tab has been on is held for your own tabs of that site too: on a look-only
  site it sends nothing for them, and under **Only these sites** it reaches no other site for them. It
  works again when the assistant lets go. A site the assistant's tab has only just been sent to can
  have its worker send a request in the moment before Tab Guard has added that site. Other requests that
  belong to no tab (a shared worker, the browser's own) are held only when a site the tab has been on
  makes them.
- **A new tab is held for a moment.** While an assistant holds a tab, a tab you open is held until
  Chrome says it is yours, which is at once for a link and up to a second and a half for a new tab page.
  If its first page was refused in that moment, it is loaded again by itself. A link you open yourself
  from the assistant's tab is held like the assistant's.
- **It does not hide parts of a page.** On a site the assistant may use, it reads everything you can.
- **Look only applies to the tab, not the hand.** While an assistant holds a look-only tab, your own Send
  in that tab is blocked as well. It works again when the assistant lets go.
- **Chrome's own DevTools count as an assistant.** A tab with DevTools open is held to the rules.
- **It is an extension you loaded, not a lock.** Anyone at the keyboard can turn it off in
  `chrome://extensions`. An assistant's extension cannot open that page, but this is not the same as an
  administrator's policy. For sites that must never be reached, also install
  [`botrbac chrome-policy`](terminal-reference.md#browser-extensions-sitehost): Chrome refuses the named extension
  on `site-off/` sites before it can attach, with no gap, and only an administrator can change it. Tab
  Guard then adds what the policy cannot do: look only, the bar, and the Activity rows.
- **Unlinked means unlimited.** Until `botrbac tab-guard install` has run and the computer is logged in,
  the extension has no rules and limits nothing. Its icon shows **!** while it is not linked, and
  `botrbac doctor` says when the role has website rules and no link. If the link breaks later, or the saved role cannot be read, it keeps the last rules it
  was given, also after the browser starts again.
- **Linux and macOS.** On Windows Chrome reads the link from the registry, which `botrbac` does not write
  yet. The macOS folders are the documented ones but were not tried; the tests ran in Chromium on Linux.
- **At most 100 sites** in each of the three lists.

## Testing it

Two tests run a real Chromium (Playwright's, or `CHROMIUM=/path/to/chrome`). CI runs them in their own
job, **Tab Guard (Chromium)**; `scripts/check`, which needs no browser, leaves them out. In a fresh
checkout, get Playwright and its Chromium first (the same lines CI runs; nothing is saved to
`package.json`):

```
npm ci --ignore-scripts
npm install --no-save --ignore-scripts playwright@1.65.2
npx --no-install playwright install chromium     # add --with-deps on a bare Linux machine
node tests/browser/tab_guard/run.mjs      # the extension, the link to botrbac, a stand-in assistant
node tests/browser/tab_guard/run.mjs webrtc     # one part of it (parts.mjs has their names)
node tests/browser/tab_guard/pages.mjs    # the website too: role page, botrbac login, Activity
node tests/browser/tab_guard/all.mjs      # both, in several browsers at once: what CI runs
node tests/browser/tab_guard/measure.mjs  # not a test: the gap and the cost given above, on your computer
node tests/browser/tab_guard/pages.mjs --shots   # and retake the pictures on this page
```

`tests/test_terminal_tab_guard.py` covers the command, the link and the pages without a browser. The cases in
`tests/tab_guard_vectors.json` are run against both the Python side and the extension's `rules.js`
(`npm test`), so the two decide a site the same way.

## Changing the extension

The extension is plain JavaScript with no build step, in `src/botrbac_cli/tab_guard_extension/`:
`sw.js` (the service worker: watching tabs, adding Chrome's request rules, talking to `botrbac`),
`rules.js` (how a site matches the role, shared with the tests), `guard.js` (the look-only bar in the
page), `webrtc.js` (takes WebRTC from a held page), `popup.*` and `blocked.*` (the two pages you see), `ui.css`. The `botrbac` side is
`src/botrbac_cli/tabguard.py`.

1. In a checkout, `uv run botrbac tab-guard install` links Chrome to your working copy and prints its
   folder; load that folder unpacked as above.
2. After an edit, press the reload arrow on Tab Guard's card at `chrome://extensions` (an edit to
   `guard.js` also needs the page reloaded). Errors show under **Errors** on that card, and
   **Inspect views: service worker** opens the console for `sw.js`.
3. Run `npm test` for `rules.js`, `uv run pytest -q tests/test_terminal_tab_guard.py` for the Python side,
   and the two browser tests above before a pull request.

Keep the `key` in `manifest.json`. It fixes the extension's ID (`EXTENSION_ID` in `tabguard.py`), and
the native messaging link only lets that ID start `botrbac tab-guard host`; a test checks that the two
match. A new permission in `manifest.json` also needs a row in
[What it asks Chrome for, and why](#what-it-asks-chrome-for-and-why).
