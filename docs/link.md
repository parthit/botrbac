# Link: one-time cards you approve

**Status: experimental.** Built from [Link's documentation](https://docs.link.com) and tested against a
stand-in for Link, not yet against Link itself. Start with test cards, which are the default.

[Link](https://link.com) is Stripe's wallet: it holds your cards. With Link connected, an assistant you choose
can ask to buy one thing. You approve that purchase in Link, and the assistant gets a **one-time card** for
it, once. It never sees the cards you saved.

> **Grok and some other assistants can connect to Link directly**, without Bot RBAC, and Link still asks you
> before each purchase. Use this page when you also want limits of your own, only some shops, hours, one
> Pause button for every assistant, and a record of what each one asked for. Connect Link one way, not both:
> a direct connection does not go through these limits.

## How a purchase goes

1. You ask your assistant to buy something. It asks Bot RBAC, with the shop, the full price and the reason.
2. Bot RBAC checks your limits. Outside them, Link is never asked.
3. You open **Bot RBAC → Link**, press **Open in Link** and approve there. Link gives you 30 minutes.
4. The assistant collects the card and pays. The card is handed over once and can't be asked for again.

You can cancel a purchase on the same page until Link has set up its card. After that Link cancels nothing:
Bot RBAC stops handing the card out, but one an assistant already has can still pay. Cancelling does not
refund an order: the shop does that.

## Turn it on for an assistant

1. **Connections → Services → Link → Connect**, and approve on Link's screen.
2. Set your **limits** on the Link page. They start at 50.00 USD for one purchase, 100.00 USD and 3 purchases
   in 24 hours, and any shop.
3. **Connections → Assistants**: set the assistant to **Read and edit** and tick **Ask to buy with Link**. It
   starts off for every assistant.
4. For set times only, add **Link** under **Connections → Hours** ([hours.md](hours.md)): from 05:00 to 05:05,
   say. Both asking and collecting the card have to happen inside the hours, so approve in time.

## Your limits

| Limit | |
| --- | --- |
| **Currency** | One. A purchase in another is refused. If you change it, buying in the new one starts 24 hours after the last purchase in the old one that is open, was paid or had its card given. Changing back works at once |
| **Most for one purchase** | Up to 500, or 100,000 yen. Link's own cap is 500 USD, so it may refuse a purchase near the top in a currency worth more than the dollar, such as euros or pounds |
| **Most in 24 hours** | All assistants together. A card that was handed over counts even if you cancel later |
| **Purchases in 24 hours** | 1 to 10, all assistants together. Asking counts, also when you say no |
| **Only these shops** | Optional. `example.com` also allows `www.example.com` and `shop.example.com` |

**Pause all** stops every assistant at once: no new purchase, and no card for one you already approved. A
card an assistant already has can still pay, and Pause tells you. **Cancel** ends it only while Link still
allows that; if it is too late, the page says **Card can still pay**.

The shop's address is what the assistant said it is. Link shows it to you, and Bot RBAC checks it against
your list, but Link's documentation does not say that a card only works at that shop. The amount is what
limits the card.

## What keeps it safe

- **Only you approve, in Link.** Bot RBAC has no call that approves a purchase, and does not use Link's
  features for spending without asking each time (delegated approval, recurring purchases, raised amounts). The
  assistant is given the address of your Bot RBAC page, never Link's approval address.
- **What you approve is what was asked.** Bot RBAC reads back what Link holds before Link asks you, and again
  before the card is used: amount, currency and shop, and no allowance on top of the price. A difference
  cancels the purchase, and so does an approval Link gives before you were asked.
- **One assistant, one card, once.** Only the connection that asked can collect the card, within a day. File
  lists, API tokens and connections shared by many agents can't use Link.
- **Stopping wins.** Pause, cancel, switching Link off for the assistant, disconnecting it or disconnecting
  Link all hold for a card already on its way, though not for one an assistant already has.
- **Card numbers are never stored or logged.** Purchases (shop, price, reason, assistant, status) are kept for
  30 days, signed so they can't be changed in the database. Link's tokens are encrypted.
- **The text you read in Link starts with what Bot RBAC checked** (amount and shop address). The assistant's own
  words come after it, in quotes, and a shop's name can't name another shop's address.
- **When something is unclear, the answer is no:** limits that can't be read count as a pause.

## What it can't do

- **The card number is in the assistant's hands** once collected, and so with the company that runs it. That
  is why it is a one-time card for one amount, and why your limits should be low.
- **An assistant that can use a browser signed in to Link, or read your texts or email, could approve for you.**
  Keep Link signed out in any browser an assistant controls.
- **A page can trick an assistant into asking.** It can't make you approve. Read the shop and the amount in
  Link before you do, and deny what you did not ask for.
- **Whoever runs the server** holds the Link connection and could change the code. Run your own copy, or
  trust who does.
- **Link's own settings can approve for you.** If your Link account is set to approve some purchases by itself,
  Bot RBAC can't tell that from your approval. Leave that off.
- Link works for people in the US, Canada, Mexico, Australia, Japan and Singapore; other countries depend on
  Link.

If something looks wrong: **Pause all**, then sign in at [app.link.com](https://app.link.com) to cancel purchases
and remove Bot RBAC.

## Set it up (operator)

Link connects only applications that Stripe has approved. You need a Stripe account in live mode.

1. Open [Link settings](https://dashboard.stripe.com/link/settings) in the Stripe Dashboard, then **Manage Link
   Agent Wallet OAuth applications → Create application**. Give it a name, a short description, a logo and
   this redirect address: `<APP_BASE_URL>/connect/link/callback`. Choose the scope `payment_methods.agentic`
   and no other.
2. Wait until its status is **Approved**.
3. Set these, and an `ENCRYPTION_KEY` if there is none, then restart or redeploy:

| Setting | Value |
| --- | --- |
| `LINK_OAUTH_CLIENT_ID` | the application's client ID |
| `LINK_OAUTH_CLIENT_SECRET` | its client secret |
| `LINK_PUBLISHABLE_KEY` | your publishable key (`pk_live_…`). A secret key (`sk_…`) is refused |
| `LINK_LIVE` | leave unset for **test cards**, which pay for nothing. `1` for real money |

**Link's `buffer_amount` setting.** Bot RBAC tells Link to allow nothing above the price. Stripe's
[Link CLI](https://github.com/stripe/link-cli) notes say Link takes that setting only from accounts it is turned
on for. If yours is not one, Bot RBAC asks without it, and goes on only if Link's answer says the allowance is
zero. Otherwise each purchase is cancelled with `link_no_buffer_setting`, before you are asked: ask Stripe to
turn `buffer_amount` on for your account.

Try a whole purchase with test cards first. Turning `LINK_LIVE` on or off ends every purchase that is under
way, so a test never turns into a real one. Everyone who can sign in can then connect their own Link.

## Tools

| Tool | What it does |
| --- | --- |
| `link_overview()` | your limits, what is left of them, and the assistant's own purchases |
| `link_request_purchase(shop_name, shop_url, amount, currency, what)` | asks for one purchase |
| `link_check_purchase(purchase_id)` | where it stands |
| `link_get_card(purchase_id)` | the card, once, after you approved |
| `link_cancel_purchase(purchase_id)` | cancels it |

### Errors

| `error` | Meaning |
| --- | --- |
| `link_not_connected`, `link_reconnect` | connect Link, or disconnect and connect it again |
| `link_paused` | you paused purchases |
| `link_over_limit`, `link_daily_limit`, `link_shop_not_allowed` | outside your limits |
| `link_not_approved` | not approved yet, denied, or Link did not give the card |
| `link_card_given` | the card was already handed over |
| `link_ended` | the purchase was stopped, is over a day old, or belongs to an earlier connection |
| `link_mismatch` | Link's record was not what was asked, so it was cancelled |
| `link_no_buffer_setting` | Link didn't say that nothing is allowed above the price, so it was cancelled. See [Set it up](#set-it-up-operator) |
| `link_card_out` | stopped, but Link can't take back the card: it can still pay |
| `link_purchase_not_found` | this assistant asked for no such purchase |
| `link_refused`, `link_rate_limited` | Link said no, or the assistant asked more than 30 times in an hour |
| `link_unavailable` | Link did not answer; the same call can be tried again |
