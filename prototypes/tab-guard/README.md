# Tab Guard (prototype)

**Status: a prototype to decide on. Not part of the package, not released, not wired to the website.**

`botrbac chrome-policy` ([terminal.md](../../docs/terminal.md#browser-extensions-sitehost)) decides which
sites an AI browser extension may touch. It cannot say what the extension does on an allowed site. This
is an experiment at that: a second extension that limits a tab **while an assistant is driving it**, in the
person's own Chrome, and leaves the tab alone the rest of the time.

## What it does

AI browser extensions click, type and read through Chrome's debugger. Chrome tells any extension which
tabs have a debugger on them, so Tab Guard checks a few times a second and, for a tab that has one:

- **Read only.** Chrome blocks that tab's POST, PUT, PATCH and DELETE requests. The assistant can look;
  a form it submits or a write it makes itself goes nowhere.
- **Sites.** That tab cannot be moved to, or frame, a site off the list. A tab taken while it is already
  on such a site is moved to a page that says so, with a link back for the person.
- **Hidden parts.** Elements matching a selector are swapped for `[hidden by Bot RBAC]` before the
  assistant reads the page, and put back when it leaves.
- **A bar and a log.** The tab shows that an assistant has it; the popup lists what was blocked.

The blocking rules are Chrome's own (`declarativeNetRequest`, scoped to the one tab), so the assistant's
extension cannot remove them. Tab Guard never attaches a debugger itself.

| | |
| --- | --- |
| [<img src="mocks/1-page-before.png" alt="A mail page as the person sees it">](mocks/1-page-before.png) The person's page | [<img src="mocks/2-page-guarded.png" alt="The same page with a Bot RBAC bar, two parts hidden and a reply not sent">](mocks/2-page-guarded.png) The same page while an assistant has the tab |
| [<img src="mocks/3-popup.png" alt="The popup: status, Read only or Can act, Sites, Hidden parts, Activity" width="300">](mocks/3-popup.png) The popup | [<img src="mocks/4-tab-taken-away.png" alt="A page saying the site is not on the assistant's list">](mocks/4-tab-taken-away.png) A tab taken on a site off the list |

[`mocks/5-website-mock.png`](mocks/5-website-mock.png) is a drawing of how this could sit on a role on the
website (`mocks/site.html`). Nothing there is built.

## Try it

`chrome://extensions` → Developer mode → **Load unpacked** → `prototypes/tab-guard/extension`. Set the sites
and hidden parts in the popup, then let an assistant's extension use a tab.

```
node prototypes/tab-guard/test/run.mjs     # the checks below, in a real Chromium
node prototypes/tab-guard/test/shots.mjs   # the screenshots in mocks/
```

Both need Playwright's Chromium (`CHROMIUM=/path/to/chrome` picks another).

## What was checked, and how

`test/run.mjs` starts Chromium with Tab Guard and a **stand-in assistant** (`test/agent`): an extension that
attaches the debugger and reads, clicks, fetches and navigates through it. It has not been tried with
Claude in Chrome or any real assistant.

- a tab nobody drives is left alone
- the guard notices the debugger, hides the listed parts (and ones added later, and after a reload)
- read only: a click on Send, and a POST the assistant makes itself, send nothing
- the tab cannot be taken to a site off the list
- when the assistant leaves, the page comes back whole and the person can send
- a tab taken on a site off the list is moved to the blocked page
- each of these is in the log

## Where it does not hold

These were tried against the prototype and got through:

- **The first moments.** The guard polls every 400 ms. An assistant that reads right after attaching gets
  the page before parts are hidden.
- **Fetching the page again.** Hidden parts are removed from the page, not from the site. In read-only
  mode GET still works, so `fetch(location.href)` returns the whole page, hidden parts included.
- **Sending data out with GET.** Only navigations are held to the site list. A GET to any host with
  data in its address goes out.

And by design:

- **No debugger, no guard.** An extension that only injects scripts is never noticed.
- **Open DevTools counts.** DevTools is a debugger on the tab, so your own tab is limited while it is open.
- **The two extensions are equals.** An assistant with the debugger can reach into the page as deeply as
  Tab Guard can, find the hidden originals, or remove the bar.
- **Read only is by request method.** A site that changes things with GET is not stopped; a page that
  POSTs just to load (some search and analytics calls) breaks while guarded.
- Settings live in the extension, not in the signed role.

So this raises the bar and leaves a record. It is not a boundary, and the first two leaks mean **Hidden
parts should not be relied on as it stands**. Read only and the site rule are enforced by Chrome and held
up in every check here.

## If it goes further

- Take settings from the computer's signed role (`site/` patterns plus new ones for mode and hidden
  parts) and send the log to Activity.
- Close the leaks that can be closed: block the tab's requests outside the listed sites altogether, and
  hide parts from page load on listed sites rather than on attach.
- Try it with Claude in Chrome itself before anything else.
