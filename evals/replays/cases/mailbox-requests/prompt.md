My assistants can write to each other through the mailbox, but a question and its answer are just two texts in a thread, so nobody can tell what is still open. Let one assistant ask another for work, follow it, and wait for the answer in the same turn:

- `send_message` takes `kind="request"` and a `subject`. That opens a request on the message's thread, with state `open`.
- `reply` takes `status`. The assistant that was asked sets `working`, `needs_input`, `done`, `failed` or `declined`. The one that asked can set `cancelled`. `done`, `failed`, `declined` and `cancelled` are final: a status sent after that is refused with the error `task_closed`.
- A new tool, `list_tasks`, returns `{"tasks": [...]}`: the requests between the calling assistant and the ones it is paired with, whichever side asked, each with at least `thread_id`, `subject` and `state`. It shows the open ones, or all of them with `state="all"`.
- `check_messages` takes `wait_seconds`, from 0 to 20 (0 is the default and works as today). The call is held until unread mail is there or the time is up, then returns the usual result.

Plain messages and replies keep working as they do now. The new tool goes to the same assistants that have the other mailbox tools.
