People only find out that something waits for them when they open the Inbox. Add browser push notifications (Web Push).

- A person turns them on per browser under Settings. The page sends the browser's subscription to `POST /push/subscribe` (form fields `csrf` and `subscription`, the JSON of `PushSubscription.toJSON()`), and `POST /push/unsubscribe` (`csrf`, `endpoint`) takes it away again.
- They get one when an assistant files an access request, when a paired person asks them for something, and when a paired person sends them a file.
- The push itself holds only the Inbox item's key, the same one `/inbox?item=` takes, encrypted to the browser (RFC 8291, `aes128gcm`). The service worker shows a fixed sentence for that kind of item and opens it in the Inbox. No app name, file name or anyone's words on a lock screen or at the push service.
- Nobody gets more than 12 an hour. The rest just wait in the Inbox.

A server admin turns it on with `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY` (base64url, as `web-push generate-vapid-keys` prints them) and `VAPID_SUBJECT`. Without them nothing changes. No new dependencies: `cryptography` and `httpx` are enough.
