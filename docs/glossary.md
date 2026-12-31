# Glossary

One word for each thing. The website, the docs and the messages an assistant gets all use these.

| Word | Meaning | You may also see |
| --- | --- | --- |
| **Assistant** | An AI app you connected: Claude, ChatGPT, Grok, Cursor. Listed on **Connections → Assistants** | "connection": one sign-in of one assistant. Connecting Claude twice makes two |
| **Coding agent** | Claude Code, Codex, Cursor or Gemini CLI, running on your computer under **Terminal** | "terminal": the computer it runs on |
| **Allowed list** | What your assistants may use. A folder includes what is inside it | "allowlist" in the code |
| **Access level** | What an assistant may do: **Read only**, **Read and edit**, **Full** (also move to trash) | `viewer`, `editor`, `admin` in the API and settings |
| **File list** | A part of your Allowed list, with its own address, for an assistant that should not see all of it | "named role" and `/mcp/role/<name>` in the code |
| **Hours** | The times one assistant may use an item, a part, or everything. No hours means any time | "window" in the code |
| **Tool role** | The tools and programs coding agents on a computer may use | "role" on the Terminal pages, the only place the dashboard says it |
| **Access request** | What you get when an assistant asks for something not on the list. It carries an **approval link** | |
| **Pairing** | A link you approved between two of your assistants, or between you and another person | `request_link`, `link_id` in the tools |
| **Sharing list** | What people you paired with may read. Separate from the Allowed list | |
| **Ask** | One question to a paired person and one answer, each checked by a person before it goes | `ask_person` in the tools |
| **Extra** | A part beyond the core (Files, Connections, Activity): Mailbox, Vault, Keys, X, Gmail, Google Calendar, Outlook and others. Off until you turn it on. README.md says which are beta or experimental | "feature", "switch" in the code |
| **Vault item** | A stored value an assistant may read by asking, each read logged | |
| **Key** | A Vault item an assistant can use and never read | |
| **Event** | A short notice an assistant can wait for: which kind, an id and the time, never the content | "MCP Events" |
| **Task** | A piece of work on the list your assistants share. One of them holds it at a time | "claim", "lease" in the tools |
| **Handoff** | One task given to another assistant or person, with the files, limits and end that go with it | "grant" in the code |
| **Sealed** | Only the other computer can open it. **Encrypted** means that our server can | |
| **Alarm**, **watch** | A time, or a file or mailbox, an assistant asked to be told about. Experimental | `clock.due`, `file.changed` in events |
| **Limit** | How much an assistant or a person may use before it stops or asks | |
| **Admin** | The person who runs a copy of Bot RBAC (`OWNER_EMAIL`). Not an access level | "operator", "owner" in the settings |
| **MCP** | Model Context Protocol, how assistants plug into outside tools. Bot RBAC is an MCP server at `…/mcp` | |
| **OAuth** | The "sign in and allow" screens. No password is ever given to Bot RBAC | |
| **Token** | A long random string that proves who is calling. Bot RBAC stores only a hash of an assistant's | |
