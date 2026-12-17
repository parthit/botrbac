# Tab Guard in pictures

Tab Guard is a small Chrome extension. It does nothing until an AI assistant (such as Claude in Chrome)
starts controlling one of your tabs. Then it limits what the assistant can see and do on that tab.

This page follows one example: your email is open and you ask the assistant to **"summarise my inbox"**.

**Status:** a prototype. Pictures 1 to 4 are real screenshots, taken with a test assistant and a made-up
email page. It has not been tried with the real Claude in Chrome yet. Picture 5 is only a drawing.

---

## 1. Your normal page

![The email page as you normally see it](mocks/1-page-before.png)

**When you see this:** all day, whenever no assistant is working.

Nothing from Tab Guard shows. Your payroll email and your account details (top right) are visible, and
**Send reply** works.

---

## 2. The assistant takes over the tab

![The same page with a dark Bot RBAC bar, two parts hidden and a reply that was not sent](mocks/2-page-guarded.png)

**When you see this:** the moment the assistant starts controlling the tab.

Three things changed:

| What you see | What it means |
| --- | --- |
| The dark bar at the top | An assistant is using this tab, and it is **read only** |
| `[hidden by Bot RBAC]` in two places | The payroll email and your account details are hidden from the assistant |
| "Not sent" under the Send button | The assistant tried to send a reply and Chrome blocked it |

**When the assistant finishes:** the bar goes away, the hidden parts come back, and Send works for you again.

---

## 3. The settings

<img src="mocks/3-popup.png" alt="The Tab Guard popup with status, mode, sites, hidden parts and activity" width="340">

**When you see this:** when you click the Tab Guard icon in Chrome's toolbar.

From top to bottom:

- **Status.** Whether an assistant has the tab you are on right now.
- **Read only / Can act.** May the assistant only look, or also send and change things?
- **Sites.** The websites the assistant may use.
- **Hidden parts.** The bits of a page the assistant should not see.
- **Activity.** What was blocked, newest first.

---

## 4. A site that is not on your list

![A page saying the site is not on the assistant's list, with a button to go back](mocks/4-tab-taken-away.png)

**When you see this:** the assistant grabs a tab on a website you did not list, for example your bank.

Tab Guard replaces the page with this message so the assistant cannot read it. Once the assistant has
stopped, **Go back to the page** returns you to where you were.

---

## 5. An idea for the website (not built)

![A drawing of a Browser section on a role page on botrbac.com](mocks/5-website-mock.png)

**When you would see this:** never, today. It is a drawing.

The idea: set the same things once on botrbac.com, per role, so you don't have to set them in each
browser. The **Activity** list at the bottom would show what assistants did in your browser, next to
everything else Bot RBAC records.

---

## What to know before trusting it

- **Read only and Sites** are enforced by Chrome itself. They held up in every test.
- **Hidden parts is not reliable yet.** In testing, an assistant could still get the hidden text two
  ways: by reading in the first half second, or by loading the page a second time in the background.
- **Not tried with a real assistant.** The first thing to check is whether it notices Claude in Chrome
  taking a tab. Everything else depends on that.

The technical details and the full list of limits are in [README.md](README.md).
