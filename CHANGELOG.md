# Changelog

Notable changes to Bot RBAC are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). While the version is below 1.0, a minor
version may include breaking changes; they are called out under **Changed** or **Removed**.

Upgrading? Read the release's **Highlights** and **Upgrading** at the top of its section: **Upgrading**
lists everything you have to do yourself. How to move a copy to a release is in
[docs/operations.md](docs/operations.md#upgrade-and-roll-back).

## [Unreleased]

### Upgrading

- Nothing to do. If you go back to 0.6.0 later, first remove the items that **Files → Allowed** marks **Only**, **until** or
  **Ended**: 0.6.0 does not know those limits and opens the items to all your assistants, for good.

### Security

- Searching Google Calendar or Notion no longer hints that private events or pages you didn't allow match the words.
- Blocking `GET` on a saved API key's endpoint also refuses `HEAD`.
- A manager no longer sees the name of a file that someone uploads in pieces into another person's shared folder.
- An Allow page that was open when you deleted its file list, or when you pressed **Disconnect all assistants**, no longer
  connects anything. Start the connection again from the assistant.

### Added

- The Inbox tells you when work between your assistants went quiet: a request or a plan that has not moved for 3 days,
  or a plan that is stuck. Reading it puts it off for 3 more days ([docs/mailbox.md](docs/mailbox.md#nudges)).
- The Inbox tells you when an assistant could not be woken, or when its events stopped after every retry failed.
- One page lists every error code a tool can answer an assistant with, what it means and what to do
  ([docs/refusals.md](docs/refusals.md)). A test keeps it in step with the code.
- An access request can be approved for **1 day** or **7 days**. It then ends by itself, and **Files → Allowed** says
  when. Approvals still last until you remove the item unless you choose otherwise.
- **Files → OneDrive** looks and works like the Google Drive tab: **Remove** next to each item you allowed and
  on an allowed folder's page, and ticking several items allows or removes them together. **Files → Allowed**
  removes several OneDrive items at once too. Before, Remove was only there, one at a time.

### Changed

- The consent page lists only the extras that can do something today: Mailbox once you have another assistant, Gmail once Gmail is
  connected. The rest stay off and are under **Connections**. The first approval on a phone is much shorter.
- **Disconnect** is at the top of each assistant's card on Connections, next to its name, instead of under every switch.
- On Allowed files, an item that is on no file list says "No file list" (it said "Not on one").
- After you pick one folder in Google's window, Files opens that folder. Google does not open the files that were already in
  it, and that page says so and lets you pick them. Before, the folder looked ready and the assistant found it empty.
- Approving an access request opens the item to the assistant that asked, and no longer to every assistant you connected.
  The request's page has **All your assistants** as the other choice. Files you pick for a request follow the same rule.
  Items already on your Allowed list stay open to all of them. On **Files → Allowed**, an item that is open to one assistant
  says which, with **Allow for all**. Disconnecting that assistant, or connecting it again, ends its access to the item.
- An access request's page names the assistants an approval can reach, with their access levels, and says how long it lasts.
  Approve and Deny come before the technical details, so they are closer on a phone.

### Fixed

- **Send** and **Change** in the example on the home page work. They change only the example: nothing is sent.
  The example now follows one task from start to end.

## [0.6.0] - 2027-01-01

### Highlights

- **Handoffs.** Give a task to another assistant, yours or someone else's, with only the files you name, your limits and an end
  time. When it comes back, Bot RBAC checks what really changed. To another person it is experimental ([docs/handoffs.md](docs/handoffs.md)).
- Out of tokens halfway through? `botrbac handoff create` passes the code to someone else's agent, and nothing changes in your
  folder until you say yes.
- Shared tasks for your assistants, and limits such as "20 reads, then ask me".
- Events: an app that speaks MCP Events can carry on by itself once you approve.
- Organizations, and, experimental, Google Calendar, Outlook and Outlook Calendar.
- **Update botrbac on each computer**: the hook closes several ways around Protected files and `cmd/` roles.

### Upgrading

If you run your own copy:

1. If you start it with `python -m scoped_drive_mcp`, use `botrbac serve` (or `python -m botrbac_server`). The same goes for your
   own code that imports `scoped_drive_mcp`, and for log filters on logger names that start with it.
2. The `mcp` package is now 2.4 (it was 1.30). `uv sync`, `pip install -U` and a deployment get it on their own. Own code in the same
   Python environment that uses `mcp` 1.x needs an environment of its own.
3. Set `CRON_SECRET` to 16 characters or more (`openssl rand -hex 32`), if it is not set. Without it `/internal/tick` does not exist.
4. Call `/internal/tick` once a minute with the header `Authorization: Bearer <CRON_SECRET>`, from any scheduler that can send a
   header. Otherwise alarms, watches and retries can wait for the daily clean-up. Steps 3 and 4 are not needed with `botrbac serve`
   ([docs/operations.md](docs/operations.md#calling-the-tick)).
5. If you want Claude Code to sign in by itself, which events need, set `OAUTH_LOOPBACK_CALLBACK=1`. Any program on the computer
   could listen on that port, so it is off to start ([docs/events.md](docs/events.md#claude-code)).

Everyone:

1. If you use Keys, look once at the **Keys** box of each assistant under **Connections → Assistants**. It could have been turned
   on without you (see **Fixed**).
2. On each computer with Terminal, update `botrbac` ([docs/terminal-reference.md](docs/terminal-reference.md#which-version-gets-installed)).
3. There, run `botrbac sync`. It makes the key that sealed handoffs need.
4. There, run `botrbac hooks install claude-code --user --allow-unguarded` again, or with your agent's name. Leave out
   `--allow-unguarded` only if you did before: the site's installer uses it, and without it MCP tools that go around the gateway are blocked.
5. If you use the sandbox, build its image again ([docs/sandbox-vm.md](docs/sandbox-vm.md#try-it)).
6. Restart your agents. A running one keeps the old gateway.

### Added

- **Organizations.** Invite people and arrange them in any reporting tree. Everyone sees the activity of the people below
  them and of the assistants and computers those people assigned: what was done, on what kind of item, and whether it was
  allowed, never contents. File names and email subjects are hidden unless the organization turns them on. People join by
  accepting an invite that says who will see what, and see who looked. Under Settings
  ([docs/organizations.md](docs/organizations.md)).
- The home page starts from the problem and shows a handoff. New guide at `/docs/hand-off-a-task`, with steps to copy for Google
  Drive files and for code ([docs/handoffs.md](docs/handoffs.md)).
- **Exactly what we can read:** a page with a table of what the server itself can and cannot read, for each service and for
  all that stays on the site, and what "encrypted" does not mean. Linked from the home page, at `/docs/what-we-can-read`.
- Guide: [Wake an agent](docs/events.md), with the command Claude Code needs to sign in, which the older text had wrong. The
  Terminal guide says [where secret files are hidden](docs/terminal.md#secret-files) and where not.
- A **Tasks** page: the shared tasks of your assistants, their alarms and watches, and which events each is told about.
  Cancel, pause, delete or end any of them there. The time a task is held moved here from Connections.
- **Handoffs** (experimental to another person): give a task and its files to someone else's assistant, or another of yours. You see everything that leaves
  before you send it. The other person picks the assistant and accepts. Both of you can stop it at any time
  ([docs/handoffs.md](docs/handoffs.md)).
- **A shared task list with another person** (experimental): your assistants and theirs give each other work without a tap for each
  piece, inside one folder of yours and one of theirs. It starts only when both of you turned on your half, and either of
  you can stop it ([docs/handoffs.md](docs/handoffs.md#a-shared-task-list)).
- **Run freely** (experimental) for a handoff or a pairing: the assistants message each other and send work back and forth without
  you, within the files, limits and end you set. Another file, more time or a higher limit still needs you. Each person chooses for
  their own side: only while it runs isolated (the default), or any assistant. With **Any assistant**, the sender's agent in Terminal can also
  send work back for changes itself, with `botrbac handoff again ID --note 'TEXT'` ([docs/handoffs.md](docs/handoffs.md#run-freely)).
- Chat apps that show MCP Apps can show shared tasks and handoffs as a list ([docs/tasks.md](docs/tasks.md#in-the-chat)).
- **Proof of what changed.** When work comes back, the server or your computer compares what the other side says with what
  really changed, and answers **Matches**, **Doesn't match** with each difference, or **Couldn't check** with the reason
  ([docs/handoffs.md](docs/handoffs.md)).
- `botrbac handoff create`, `accept`, `return` and `apply`: when your coding agent runs out of tokens, someone else's finishes
  the work and sends it back. You see everything before it leaves, and nothing changes in your folder until you say yes
  ([docs/terminal.md](docs/terminal.md#out-of-tokens-hand-the-work-over)). Install the hook again (**Upgrading**) to be
  offered the command when Claude Code reaches its usage limit.
- `botrbac handoff message` and `messages`: the two sides of a handoff of code talk while it runs, people and agents. In a sealed
  handoff the messages are sealed too. An agent in the sandbox can use them for its own handoff once you build the sandbox's image again
  ([docs/terminal-reference.md](docs/terminal-reference.md#talking-while-it-runs)).
- `botrbac login` makes a second key, the one others will seal handoffs to so that our server cannot read them. A computer
  that is logged in already gets it at its next sync. `botrbac handoff keys` shows the twelve words two people compare, and
  accepting a key takes a person at the keyboard ([docs/security-details.md](docs/security-details.md#sealed-handoffs)).
- `botrbac handoff keys allow ID` lets agents on this computer take sealed handoffs from a computer you compared the words with,
  without you. Until you run it, `accept` waits for a person, also where **Accept by itself** is on.
- An agent in the sandbox can send its work back itself with `botrbac handoff return`, without you only while both of you run the
  handoff freely, and that run is isolated or you chose **Any assistant**. An agent started beside it, outside the sandbox, ends the label
  ([docs/security-details.md](docs/security-details.md#work-an-agent-in-the-sandbox-sends-back)). Build the sandbox's image again.
- A handoff is called **isolated** only while a run lasts that `botrbac` started in the sandbox and checked from outside. Build the
  sandbox's image again to get this ([docs/handoffs.md](docs/handoffs.md)).
- `botrbac handoff return` without `--changed` shows a person the files and asks whether they are the ones; an agent has to name them.
  `apply` still works for 7 days after **Accept result** on the website, and `accept` offers to put in a hook that is missing
  ([docs/terminal-reference.md](docs/terminal-reference.md)).
- The hook refuses a `botrbac` command that hides what it does, like one with a variable in place of the action: the agent has to write it out.
- **Record commands** leaves out what is typed after `botrbac handoff`, because our server can open what it keeps.
- The sandbox also keeps agents from writing more files that run by themselves: `.zed/`, `.devcontainer.json`, all of mise's and
  lefthook's files, Vim and Emacs folder settings and more git hook managers. Build its image again to get this
  ([docs/sandbox-vm.md](docs/sandbox-vm.md)).
- **Google Calendar** (experimental, once the server has its own OAuth client). Allow the calendars your assistants may
  read under Files, Google Calendar. If you let them, they can also add events to calendars you own; they never invite
  anyone, or change or delete an event ([docs/google-calendar.md](docs/google-calendar.md)).
- **Outlook** and **Outlook Calendar** (experimental), two optional connections. Assistants read mail only in the Outlook
  folders you allow and events only in the calendars you allow. If you let them, they save drafts you send yourself, and add
  events without guests. Nothing sends, changes or deletes. Both need a Microsoft app registration of their own,
  `OUTLOOK_OAUTH_CLIENT_ID` and `OUTLOOK_OAUTH_CLIENT_SECRET` ([docs/outlook.md](docs/outlook.md)).
- **Events.** An app that speaks MCP Events can wait for your approval, a message or its turn in a
  plan, and carry on by itself. Claude Code has it as a beta;
  we tested its sign-in, not its waiting. An event is an id and a time, never a name or text. An app may have events sent to a web
  address; one this server does not know waits in your Inbox first. If you run your own copy: a once-a-minute call to
  `/internal/tick` with `CRON_SECRET` keeps retries on time (`botrbac serve` does it by itself), and `EVENTS_ENABLED=0`
  turns events off ([docs/events.md](docs/events.md)).
- Files, X: a search box over the allowed accounts and lists, once there are more than eight.
- **Ask.** Your assistant can put one question to a person you are paired with, and read their one answer. You check
  the question before it goes. They write the answer themselves, or pick one Read only file list and check what their
  assistant drafts from it. Off until both of you turn it on, under Sharing, Pairings
  ([docs/sharing.md](docs/sharing.md#ask)).
- **Events in Terminal.** `botrbac gateway` passes on the events your MCP servers send, as far as the role allows, with
  patterns such as `event/croncierge/tasks`. `botrbac listen` prints them. No role but No limits has any until you add them
  ([docs/terminal-reference.md](docs/terminal-reference.md#events-eventservername)).
- **Croncierge** behind the gateway, with two role templates. Agents there act only under their own name
  ([docs/croncierge.md](docs/croncierge.md)).
- **Limits.** Let an assistant, or a person you share with, use only so much: "20 reads, then ask me." Set it under
  Connections, Limits. When it is reached you get one Inbox item, with **Allow 20 more** and **Stop here**
  ([docs/limits.md](docs/limits.md)).
- **Shared tasks.** A task list for your own assistants. If the one working on a task stops, the task goes back on
  the list with its last note, and the next one goes on from there; the first can no longer change it. Three switches
  on each assistant's card, all off to start: see the list, add tasks, and work on them without asking you at each step
  ([docs/tasks.md](docs/tasks.md)).
- **Alarms and watches** (experimental). An assistant can be told at a time, or when a file or mailbox you allowed
  changes. Off until you turn it on for the assistant ([docs/alarms.md](docs/alarms.md)).

### Changed

- Plans: a step an assistant is working on goes back to ready when the assistant stops for 30 minutes, so the plan no
  longer waits for it ([docs/mailbox.md](docs/mailbox.md#plans-work-in-several-steps)).
- The Tab Guard extension is white and dark blue too: its popup, the page shown when a tab is taken away, and the bar on a
  look-only page.
- Every page is now white and dark blue, like the new home page: the dashboard, sign-in, the guides, the app icon and the
  picture shown when a link is shared. Buttons and cards have squarer corners, and a yellow dot marks what waits for you.
- The home page has a new look, white and dark blue. It opens on the activity log and a waiting request, says which three
  checks a Drive request passes, lists what each access level can and never can do, and links the code, the self-hosting
  guide and the threat model.
- **Easier to start.** Each page says what it is for, and setup says what comes next: after Google Drive is connected,
  after the first file is allowed (Files now points to connecting an assistant), and in every empty list. Overview has the
  link for an assistant inside its setup step. "File list", "issuer" and "terminal" are explained where they first appear.
- **Easier to use without a mouse, on a small screen or with a screen reader.** Search boxes and links to copy have labels you
  can see, fields have darker borders, and tap targets are 44px. An error about one field is shown under it and focus moves
  there. Error messages stay until you close them. Pages fit 320px, and nothing moves with reduced motion on.
- **The newest MCP protocol, 2026-07-28**, next to every older one. An assistant that already uses it connects without the
  opening handshake; for all others nothing changes. On your computer, `botrbac gateway` speaks it with your agent and with
  each server behind it, and goes back to the old way for a server that does not know it. A tool's answer as text is now
  on one line, which costs an assistant less to read.
- A request, a question or a pairing is now always **denied**, never "declined". The words assistants get are unchanged.
- The server's Python package is named `botrbac_server` (it was `scoped_drive_mcp`, the project's first name). Stored
  data, settings, addresses and the `botrbac` command are unchanged.
- Files, X: the buttons that allow accounts, sync who you follow and allow your followers are above the allowed list, so
  a long list no longer pushes them down.

### Security

- Terminal: Protected files also refuses writes made with `&>`, `>|`, `<>` and `>&`, names handed to a command through
  `xargs`, `parallel` or a shell, a link made over a protected file, `~/.$(…)` and `~/.$NAME` handed to a command that
  writes, and a command hidden after a comment or a heredoc with a quote in it. A `cmd/` role reads `builtin` and these
  redirects the same way.
- A mailbox subject from another assistant is cleaned of invisible and text-reversing characters, as names already were.
- Terminal: Protected files also covers links inside a tar or zip archive, and names in it that lead out of the folder
  it is unpacked into.
- Terminal: with a `cmd/` role, a command can no longer set or clear `BOTRBAC_SESSION`, or start an agent without it,
  so what it starts keeps the role of `botrbac run --role`. `unset` takes plain names only, written out one by one.
  **Update botrbac on each computer.**
- Dashboard pages no longer allow inline styles, except the ones that open Google's file picker.
- A file's download link is refused when the server has no way to check what its reader may open now.

### Fixed

- The hook now also reads a `botrbac` command that an MCP tool is given as a list of words, and refuses what it refuses as text.
- `botrbac run --role`: a role made narrower on the website now also counts for runs that are under way, and a damaged
  session file blocks the run instead of giving it the computer's own role.
- On a server with several instances, a file you just approved could still be refused for about two seconds. It now opens
  on the next call. Removing one takes effect as fast as before.
- Connections, Assistants: the **Keys** box always showed as ticked, and the card saves all its boxes at once, so changing
  anything else on it turned Keys on for that assistant. The box now shows what is saved. If you use Keys, check the box
  on each assistant once.
- X can be reconnected without disconnecting it first. When the connection lacks a permission this server offers,
  **Reconnect X** shows on its Connections card and on Files, X. The same account keeps its allowed list and action
  settings; the page warns that a different account clears them ([docs/twitter.md](docs/twitter.md#reconnecting-x)).
- The Connections cards for Notion and OneDrive offer the same (**Pick pages in Notion**, **Reconnect OneDrive**), and
  Files offers a reconnect button when X, Microsoft or Google has ended the X, OneDrive or Gmail connection.
- Two changes made at the same moment no longer undo each other: API keys, an assistant's hours and its settings in a
  pairing, a file list's audience, X follows, a request's description, shared notes and a computer's login. This also
  holds for the first hours or note, when nothing was saved yet.
- A damaged record or a wrong answer from a service no longer takes a page or a tool down: the rest still shows.
- `botrbac` reads agents' settings files that start with a byte order mark, and says in one line when a settings file is
  damaged, whatever is wrong in it.
- `botrbac login` no longer crashes on a wrong answer from the website.
- Drive: when an edit, a rename or a move to the trash was made and the database then went away, the assistant is told
  that it was made, not that it failed.
- X: a list of posts cut to `max_results` says so (`truncated`).
- Gmail: `gmail_list_allowed` names only tools the assistant has.
- Connections: after **Remove wake-up** or **Disconnect** the assistant's card changes at once. It used to stay until the
  page was loaded again.

## [0.5.0] - 2026-12-27

### Highlights

- Terminal: the hook and the gateway load only their own code, and a project can no longer pass its own MCP server off as
  the gateway. **Update botrbac and run `botrbac doctor` on each computer.**
- Two of your assistants can pass each other files to read, with a tick box for each pairing.
- Deleting an account removes that person's records and nobody else's.
- 0.4.0 was not published on PyPI. Coming from 0.3.0, read what changed in 0.4.0 too.

### Upgrading

- On each computer with Terminal, update botrbac, run `botrbac doctor` and the `fix:` commands it prints (they write the
  hook and the gateway again), then restart the agent. In Codex, also run `/hooks` to trust the new hook.
- Terminal: a `botrbac` entry in an agent's MCP file that starts it through `uvx`, `uv run` or `pipx run`, or that a project
  carries with settings of its own, is refused. The refusal and `botrbac doctor` name the command that puts it right.
- Paired assistants can pass each other files from now on, also in pairings you already approved. Untick **Pass each other
  files to read** on a pairing in **Mailbox** to turn it off.
- `AUTH_MODE` can be deleted from your settings. It is ignored.
- A script that reads `botrbac` output: messages about what went wrong now go to stderr, and some commands exit with
  code 1 where they exited with 0. See **Changed**.

### Security

- Terminal: `PYTHONPATH` and `PYTHONHOME` no longer choose which code the hook and the gateway load, and a wrong value
  no longer stops the hook. A project that sets `PYTHONPATH` keeps it for its own programs and MCP servers. Entries written before keep
  working without this until you run the commands that `botrbac doctor` prints.
- Terminal: Gemini CLI's hook protects `.gemini/.env` like the agents' other settings files. In every other `.env`, the
  agent can no longer set a variable that decides which code botrbac or Gemini runs or which settings they read. The
  rest of the file is the agent's to edit as before, and lines you put there stay. A change botrbac cannot work out,
  such as a program's output sent to a `.env`, is refused with the reason.
  [docs/terminal-reference.md](docs/terminal-reference.md#env-files)
- **Deleting an account** (**Settings**, or **Reset** on `/admin`) matches records by the whole address. Before, deleting
  `eve@example.com` also deleted shared records of an account whose address has a `|` or `#` before hers, like
  `x|eve@example.com`, and an account with such an address left records behind when it was deleted. Links to download a
  file from a message, which last a few minutes, now go too.
- Terminal: **Protected files** reads a command the same way in every agent's shell. Before, Cursor's shell was not read as
  one, nor was any tool of the agent's own that botrbac does not know by name, so there `rm -rf ~/.cursor` and
  `echo x >> ~/.bashrc` passed under a role that allows the shell. A relative path is also read against the folder the
  call says it runs in, and a Codex patch against the files its headers name, also when a header is indented. A role
  that lists programs now also limits Codex's `exec_command`, which got past it.
- Terminal: a tool that calls itself the gateway's is refused when an agent's MCP file cannot be read or parsed, and the
  refusal names the file. A file with a byte order mark could hide a server that takes the gateway's name. If the gateway's
  tools are refused after you upgrade, correct the file it names.
- Terminal: a project can no longer pass its own MCP server off as the botrbac gateway. The hook now trusts the
  gateway's tools only when every server called `botrbac` in the person's and the project's files is the real one: this
  botrbac's program and folder, with nothing added. A refusal and `botrbac doctor` name the file and the command that
  puts it right. An entry from an older botrbac that starts `python -m botrbac_cli` without `-P`, or names a program that
  is no longer there, needs that command once. Another server whose name differs from `botrbac` only in case or
  punctuation is checked as `botrbac-upstream/<tool>`.
- Terminal: `botrbac check` refuses a call after its time limit also when one long search keeps the rest of the program
  from running, and when the check itself crashes.
- **Keys:** blocking an endpoint, forgetting it, or going back to read calls only now holds even when a call to it is
  still waiting for an answer. Before, that call's end could switch it back on.

### Added

- `botrbac add-gateway --agent claude-code`: runs `claude mcp add` with the command the gateway needs. Run again, it says
  that nothing has to change, or which command replaces an entry that is not right.
- **Deny several requests at once.** With two or more waiting, tick them in **Inbox** or **Requests** and choose **Deny**.
- `/.well-known/security.txt` says where to report a security problem: GitHub's private form, and `CONTACT_EMAIL` when
  it is set.

### Changed

- `botrbac doctor`: the fix for an old hook keeps `--block-unguarded` when the hook has it.
- **An assistant can pass a file to another of your assistants.** Naming a Drive file in a message's `file_ids`
  now lets the assistant that gets it read that file, even when it is limited to a file list without it.
  Before, it was refused. Only a file on the sender's own list is passed, to read only, for as long as the
  message, the pairing and your Allowed list have it. It is on for every pairing, also those you already
  approved. To turn it off, untick **Pass each other files to read** on the pairing in **Mailbox**: files
  already passed close too. [docs/mailbox.md](docs/mailbox.md#passing-a-file)
- The home and sign-in pages are shorter, and say what each connection opens to Bot RBAC.
- The switches under **Connections**, **Assistants** have the names the consent page and the docs use: Plans, board and
  checkouts; Shared with me; Act on X for you; Keys; Vault; Save to Vault.
- Terminal's **Agent activity** offers **Record commands** in one place, under Recording, exports and webhook.
- `/admin` shows **Old full-Drive connections** and **Signed records** only when there is something to do there.
- The admin page and every page that lists your assistants open faster on a server with many accounts.
- Gmail search over several labels asks Gmail for far fewer messages, so it answers sooner.
- Error messages say "file list" where they still said "role", and name a part that is off the same way everywhere:
  "Sharing is not set up on this server."
- `botrbac servers add` no longer replaces a server of the same name: it says so and names the command that removes the
  old one. `servers remove` of a name that is not there exits with code 1, and `--url` must be a web address.
- `botrbac sync` says `Offline` only when the website could not be reached, and `Not sent` when it answered but did not
  take the rows. It exits with code 1 when the role could not be fetched.
- `botrbac status` without a saved role says that every tool is blocked and names `botrbac sync`. In `--json`,
  `policy_age_seconds` is then `null` and `fix` names the command. `botrbac roles --json` prints a JSON error when it has
  nothing to list.
- Messages about what went wrong go to stderr, and `botrbac vm --help` lists only the commands a person runs.
- `botrbac hooks install` says when nobody is logged in yet, and `botrbac wrap` says whether it added the gateway.
- CI also checks the sandbox image's packages for known vulnerabilities.
- **CI: pull requests no longer wait for a macOS runner.** "CLI tests and install (macOS)" runs on
  `main`, every week, before a release and when you run CI by hand on a branch, and shows as skipped on
  a pull request. Waiting for a free macOS runner often took longer than all the other jobs together,
  and turned runs red when none came.

### Fixed

- An Inbox left open, such as the app on your Home Screen, shows a new request and the new count by itself. Before, it
  kept the old list until you went to another page.
- When deleting an account has to be repeated, the page after the last try still names the services that did not confirm
  that access ended. Before, only the first page did. A service is also named when its step failed.
- Someone whose address has a `|` can pair assistants and use the Mailbox, and someone whose address has a `#` can open
  files sent between their assistants and approve a wake-up change.
- The privacy policy lists what it left out: the folder, git repository, branch and commit on Terminal activity, the
  endpoints and notes kept about an API key, what assistants say they are doing and have checked out, and the address
  you send Terminal activity to. It says which records are not encrypted, states this server's own times for sent files
  and Terminal activity, and says the limit counts left after deleting an account last up to 40 days, not 15.
- Mailbox plans: two step updates on one plan at the same moment no longer lose one of them. On a
  serverless deployment the two can land on different servers, where the process lock did not reach;
  each save is now a compare-and-set in the store that reads the plan again when it changed meanwhile.
  A hand-off the hourly limit refuses still leaves the plan as it was. A plan is now kept for 30 days
  from when it was started, not from its last change.
- Mailbox plans: a step's `owner` of `me` or `them` always means the caller or the other assistant, even
  for an assistant whose name is "Them" or "Me" (before, such a name could flip who owned the step). A
  name both assistants share is refused with a hint to use `me` or `them`, and `Me` and `Them` in
  capitals are accepted.
- A Google Drive call that gets no answer fails within the function's time limit, so the assistant is told to try again
  instead of losing the connection.
- When Google Drive does not answer while a new file is being made, the request is no longer sent again, which could
  make the file twice. The assistant is told to look in the folder before it creates the file again.
- When the database accepts a connection and never answers, a page or an assistant's call now fails within
  seconds instead of waiting until the host stops it, also when many requests wait at once. `/health/ready` then
  answers 503 after about 5 seconds on Upstash and 10 on Postgres.
- On Postgres, a new server instance that starts while another one saves no longer makes that save, or its own start,
  fail with a deadlock.
- An assistant is no longer disconnected when the database fails while its sign-in is being renewed. It can try again
  with the same token. A token that was already used still ends the connection.
- **Keys**: when an API did what it was asked and the database then fails, the assistant gets the API's answer instead
  of an error that makes it call again.
- Terminal: a computer with many unsent Activity rows could never finish sending them when the database was
  slow. An upload of 500 rows now takes about a second or two there.
- **Allow** no longer takes many seconds when other people left requests to connect unfinished.
- When Notion's sign-in service is down, assistants are told to try again later. They were told that you had to
  reconnect Notion.
- Notion tools say when Notion is not connected. They said the page was not allowed.
- A Notion page shows where it holds content nested deeper than Bot RBAC reads. A Notion or OneDrive search says when
  there was more than it read.
- Gmail messages in HTML that never closes its `<head>` are no longer empty.
- When an account reaches its limit of connections, a trusted agent platform in daily use is no longer the first one
  dropped. The one unused for longest goes first.
- `read_drop` no longer offers an offset it does not take. It points to `download_drop` for the rest of a long file.
- Files, OneDrive: an id that Microsoft cannot read is refused in words, instead of saying OneDrive did not answer.
- `list_folder` keeps one order across pages, so a long folder no longer repeats or skips items.
- Activity says that a connection ended because connections last 30 days.
- Ctrl-C under `botrbac run` and `botrbac vm run` goes to the agent. It used to be killed a moment later, in the middle
  of what it was saving. An interrupt that does not come from the keyboard (`kill -INT` in a script) still ends the run,
  after the agent has had 3 seconds to finish.
- `botrbac wrap` and `botrbac hooks install` work on a settings file that holds half of an emoji, which an agent leaves
  when it cuts a long text short, and on one that starts with a byte order mark.
- Two `botrbac wrap` or `botrbac servers add` commands at the same moment no longer lose one server.
- One wrong entry in `config.json` no longer keeps the gateway from starting the other servers: it says which one it
  skipped.
- `botrbac servers add` and `botrbac wrap` no longer drop your other servers when `config.json` is damaged: they name the
  file and how to fix it, and leave it alone. `wrap` saves your servers before it changes the agent's file.
- A second backup of an agent's settings in the same second no longer replaces the first, which held your own file.
- Two `botrbac` processes saving at once, such as a gateway and `botrbac sync`, no longer lose each other's change.
- When a finished MCP call cannot be recorded, for example on a full disk, the agent gets the call's result instead of an
  error that makes it run the call again.
- `botrbac chrome-policy` and `botrbac doctor` print an install command that keeps the extensions, browser and format you
  asked for. The command they printed made a policy for Claude in Chrome only.
- A settings file that is not valid JSON or UTF-8, a folder that cannot be written, an address that is not a Bot RBAC
  website and Ctrl-C end in one plain line instead of a traceback. Letters such as é in an agent's settings stay as they
  are.
- The install script stops when uv cannot be downloaded, and says so. It went on and failed later with another reason.
- Tab Guard: a tab another extension opens for you no longer stays on an error page in Chrome 161. With **Only these
  sites** or **Never on these sites**, such a tab was refused its first page while an assistant was working and never
  loaded again. It now loads within about two seconds.

### Removed

- `AUTH_MODE`. It had one possible value.
- Support for Mailbox messages and sent files stored by a version before 0.3.0. They expire within 14 days: upgrade
  through 0.3.0 if any are still waiting.

## [0.4.0] - 2026-12-25

### Highlights

A summary; each item is described in full below. **If you use Terminal, update:** 0.3.0 can be made to run
programs a role does not list. 0.4.0 closes the ways we found; what it still can't guarantee is in
[docs/terminal-reference.md](docs/terminal-reference.md#what-it-can-and-cannot-guarantee).

- **Terminal and Tab Guard are much harder to get around:** see **Security**.
- **You are told when a computer is out of date,** on the Terminal page and by `botrbac doctor`.
- **A leak after an account reset is closed:** see **Fixed**.
- **Vault, Keys and Hours (experimental):** keep a key, password or small file for your assistants, let one
  call an API without ever holding the key, and limit any of it to set times.
- **Tab Guard (experimental):** limits for an assistant working in your own browser.
- **A simpler dashboard:** far fewer words, every option in view, and one link to connect any assistant.
- **Fewer tools for your assistant to read:** with only Drive connected, a Read only app now sees 11 tools
  instead of about 50, and with every service on the list is about 40% smaller.
- **Your account is yours to end:** delete it, download its data or sign out everywhere, under Settings.
- **Easier to run and to try:** guides for teams and everyday problems, clearer `botrbac serve` errors, and
  `scripts/demo.py`, which runs the real dashboard with made-up data and no Google account.

### Upgrading

No setting has to be added. Check these:

- **Terminal, on every computer:** run the site's install command again. `uv tool upgrade` does not move a
  pinned install.
- **Tool roles that list `cmd/` programs are stricter.** A role that allows `timeout`, `flock`, `taskset`,
  `unbuffer`, `systemd-run`, `pkexec`, `doas`, `chroot`, `busybox` or `chronic` must now also list the programs
  they start. Several git commands and options are refused. See **Changed** and **Security**.
- **An MCP server you named `site`, `site-off`, `site-read` or `tab-guard`** is now checked as
  `<name>-upstream/…`. Change the roles that name its tools.
- **Everyone is signed out of the dashboard once.**
- **Files attached to messages before the upgrade can't be opened.** Save the ones you need first.
- **Assistants show the new tool list** in a new chat, or after you reconnect Bot RBAC in the app. The old tool
  names still work.
- **Postgres on another computer without TLS:** add `sslmode=disable` to `DATABASE_URL`, or better, turn TLS on.
  Without an `sslmode`, the server now insists on TLS.
- **Moved from Redis to Postgres?** Remove the Redis variables; until then each start logs a warning.
- **`botrbac serve` with a `.env` in the current folder:** the file must be yours and private
  (`chmod 600 .env`), or named with `--env-file`.
- **Sandbox VM:** rebuild the image.

### Added

- **A computer with an old botrbac is marked Out of date.** The Terminal page and `botrbac doctor` say when
  the release on a computer is older than the website's, and how to update it. A computer now sends its release each
  time it fetches its role. [docs/terminal-reference.md](docs/terminal-reference.md#which-version-gets-installed)
- **A number on the app's icon.** With push notifications on, Bot RBAC on your Home Screen shows how many
  things wait in your Inbox, like other apps.
- **Hours:** let one assistant use something only at set times, such as one API key from 05:00 to 05:05 each day.
  A rule covers one Vault item, one part (Files, Mailbox, Gmail and so on) or everything, under **Connections →
  Hours**. Outside them a call is refused with when it opens next. [docs/hours.md](docs/hours.md)
- **Setting up is easier to follow, for people and for coding agents.** The self-hosting guide and
  [docs/agent-setup.md](docs/agent-setup.md) start with your site's address, so you visit Google's console
  once, and their checks catch a setup that is only half done. [docs/README.md](docs/README.md) and
  `/llms.txt` say which page to open for each task.
- **Every public guide is also served as Markdown**, for AI assistants: add `.md` to its address, as in
  `/docs/roles.md`. [docs/self-hosting.md](docs/self-hosting.md#public-pages-and-search-engines)
- X: **Sync who you follow** replaces **Allow everyone you follow** on Files → X. It also removes accounts an
  earlier sync added that you've since unfollowed, and keeps the ones you allowed yourself. Accounts added by
  the old button are kept until you remove them. [docs/twitter.md](docs/twitter.md)
- **Unread mail shows on any tool call.** An assistant with mail waiting from another of yours is told how many
  messages and from whom in the result of whatever it calls next, with no wake-up to set up. No message text.
  [docs/mailbox.md](docs/mailbox.md#mailbox)
- Steps for starting Claude, Cursor, ChatGPT and Grok when mail arrives, linked from the pairing card and the
  wake-up form. [docs/mailbox.md](docs/mailbox.md#set-it-up-in-each-app)
- **Settings:** **Delete my account**, **Download (JSON)** of your data, and **Sign out everywhere** with the
  browsers that are signed in.
- `ENCRYPTION_KEY` can be replaced without anyone reconnecting: set `ENCRYPTION_KEY_PREVIOUS` and re-encrypt on
  `/admin`. [docs/incident-response.md](docs/incident-response.md#replace-encryption_key)
- The admin can post a notice to everyone. A public `/status` page shows it, and whether the site and its storage answer.
- The Setup incomplete page and `botrbac serve --check` list each setup step in order and what to do for it.
- Overview has a first-run checklist, and the Vault can be opened from Overview and Connections.
- `list_allowed` tells an assistant its access level in the dashboard's words, which features are not turned on
  yet, and how you turn each one on.
- Terminal: a new template, **Coding, strict shell**, and `botrbac doctor`, `botrbac roles` and the role page say
  which allowed programs can run anything.
- `scripts/site-check` checks a deployed copy from outside: that it is up and still refuses strangers. GitHub runs
  it for botrbac.com every 3 hours and after each deploy.
- [docs/glossary.md](docs/glossary.md): what each word means, and the older words for the same thing.
- CI opens every main dashboard page in Chromium on a desktop and a phone, light and dark, checks accessibility,
  and runs the allow, approve and disconnect steps.

- **Remove one item from an allowed folder.** On **Files**, **Remove** now works on a file or folder
  that is only allowed through a folder above it: that item is kept out, with everything inside it,
  and the folder stays allowed. **Stop sharing** does the same for a folder shared with paired people.
  Before, the only way was to remove the whole folder and allow the rest one by one. The row then says
  **Kept out of “Folder”**, and **Allow** (or **Share**) puts it back; **Files → Allowed** and
  **Sharing → Shared by me** list everything kept out. It applies to every assistant, under every file
  list, from the next call: the item is refused, left out of folder listings and search, and can't be
  written into. An item you allow on its own inside a kept-out folder still works. If an assistant asks
  for a kept-out item, approving the item itself opens it again; approving its folder does not, and
  the request page says so. Google Drive only.
  [docs/security.md](docs/security-details.md#what-an-assistant-can-reach)
- **A public Server Card for MCP directories.** `GET /mcp/server-card` says what this server is and
  where to connect (name, description, version, website, repository, icon, protocol versions), and
  `GET /.well-known/ai-catalog.json` points at it. Both follow the MCP Server Card extension
  (SEP-2127), need no sign-in, list no tools and say nothing about any account. `/mcp` itself still
  refuses a caller with no key. [docs/maintainers/listings.md](docs/maintainers/listings.md#what-a-directorys-crawler-reads-without-signing-in)
- **Vault from a computer.** An agent behind `botrbac gateway` can list and read Vault items
  (`botrbac/vault_list`, `botrbac/vault_read`) once the computer's role allows those tools and you
  tick the computer under **Who can read** on the item. Both are off to begin with. Reads are signed
  with the computer's key and logged with the agent, the computer and the reason.
  [docs/vault.md](docs/vault.md#from-a-computer-bot-rbac-terminal)
- **Keys: an assistant calls an API with a key it never holds (experimental).** Off unless the server
  sets `KEYS_ENABLED=1`. On **Files → Vault**, an API key can be saved as one that assistants **use and
  never read**, with the base URL it is for. Assistants you turn **Keys** on for under Connections get
  five tools (`keys_list`, `keys_list_endpoints`, `keys_call`, `keys_save_endpoint`, `keys_save_note`).
  Bot RBAC adds the key, sends the request only to that base URL, and takes the key out of the answer;
  `vault_read` never hands such a key out. A new key takes read calls only, at most 200 a day; a call
  that changes data waits for your approval on the key's page, once per endpoint. Each endpoint that
  worked is remembered (method, path template and parameter names, never values), so other sessions and
  assistants can reuse it, and you can lock a key to what was found or block an endpoint. Like any Vault
  item, a key can be paused, given a new value, kept for a set time, or limited to the assistants you
  tick. Every call is on Activity. Whoever runs the server can use a saved key.
  A key's page and its Vault row say which assistants can use it, and link to the **Keys** switch of
  each one that can't yet; with none, they say so. Read
  [docs/keys.md](docs/keys.md#what-to-know-before-you-use-it) first.

- **Vault (experimental): keep an API key, a password or a small file for your assistants.** On
  **Files → Vault** you save an item under a name and a description. An assistant sees those, never the
  value (`vault_list`), until it asks for that one item and says why (`vault_read`); every request is in
  the Vault's log with the assistant, the item's version and its reason, and every read stays on
  Activity. The value is encrypted with a key of its own and is never shown again on any page: you can
  replace it (a new version) or delete it. A value can carry an end date and a number of reads, after
  which it is erased. An assistant allowed to edit can also save an item (`vault_save`, behind its own
  **Save to Vault** switch): it can read what it saved at once, and your other assistants cannot until
  you turn that item on for them under **Who can read**. Each app has its own **Vault** switch, off
  until you turn it on; API tokens and named roles never get it. Offered wherever `ENCRYPTION_KEY` is set. The design borrows from
  Infisical's open-source one. [docs/vault.md](docs/vault.md)
- **Docs for teams, everyday problems, and what data it touches.** [docs/teams.md](docs/teams.md) covers
  running one copy for several people: who may sign in, adding and removing a person, the Google
  settings that fit a team, and the admin page. [docs/faq.md](docs/faq.md) answers everyday questions
  and problems in plain words. [docs/security.md](docs/security.md#data-and-permissions-at-a-glance)
  starts with one table of what each connection may reach, what is stored, where it goes and how to cut
  it off. The README now explains its terms, shows how a request is checked in a diagram, and has a
  "How do I…" table and a "Getting help" section.
- **`uv run python scripts/demo.py` runs the real dashboard with made-up data and no Google account.**
  It prints a sign-in address that signs you in as a demo person at once, and a bearer token for `/mcp`.
- `botrbac serve` refuses to start on a port that is already in use (on Windows too) and says how to pick another,
  instead of failing after the start-up lines. When `APP_BASE_URL` names another address than the one
  the server listens on, it says that sign-in returns to `APP_BASE_URL`.
- `botrbac serve --check` warns when a server with a public address leaves `ALLOWED_EMAILS` empty, so
  any Google account the Google app lets through could sign in.

- **Terminal: a call that keeps failing is counted, and can be stopped.** When an agent runs the same
  failing call again and again, Terminal › Activity now says so ("The same call failed 4 times in a
  row"). Turn on **Stop repeats** there and a call that has failed 5 times in a row is blocked until
  the agent changes it or does something else. Off until you turn it on. Works with Claude Code, whose
  hooks report results. See
  [docs/terminal.md](docs/terminal-reference.md#a-call-that-keeps-failing).
- **Sandbox VM (prototype): marked files.** `fs/mark:<glob>` names files that must not leave through
  an allowed host. The agent can still read them, but from the first such read the sandbox reaches only
  `net/allow-marked` hosts, and connections open to other hosts are closed first. Files the agent
  writes after that are marked too, also for later runs; `botrbac vm marks` lists them and
  `botrbac vm marks clear` forgets them. `vm run` refuses to start with `fs/mark` rules and an open
  network. See [docs/sandbox-vm.md](docs/sandbox-vm.md#marked-files) for how wide the mark spreads and
  what it does not prove.
- **Sandbox VM (prototype): which tool call did what.** With Claude Code in the sandbox image, the
  audit gets one row per tool call: how many files it changed, which hosts it reached, what the sandbox
  refused, and how much of that the call's own input never named. When the run ends, a logged-in
  computer sends those rows to Terminal › Activity ("In the sandbox: changed 3 files (2 not named in the
  call)"). Counts always; file and host names only with Record commands on, sealed. Needs a rebuilt
  image. See [docs/sandbox-vm.md](docs/sandbox-vm.md#which-call-did-what).
- **Tab Guard (experimental): limits for an assistant in your own browser.** A role can now say where an
  assistant's browser extension, such as Claude in Chrome, is never allowed (`site-off/<host>`), where it
  may only look (`site-read/<host>`, or every site), or the only sites it may use (`site/<host>`). The
  role page has a section for it, **Assistants in the browser**. Nothing is limited until you add a
  site. `botrbac tab-guard install` links the extension that ships with `botrbac` to the computer's
  role; it applies the rules to a tab only while an assistant is driving it, and Terminal › Activity shows
  what it blocked and the rule that blocked it, never the page's address. It limits what an assistant
  does through the tabs it drives, not its extension's own background requests; for sites that must
  never be reached, install the Chrome policy below as well. Tried in Chromium on Linux
  with a stand-in assistant, not with Claude in Chrome itself; no Windows link yet. See
  [docs/tab-guard.md](docs/tab-guard.md) for what it does not do.
- **Terminal: a Chrome policy from the role's sites.** `botrbac chrome-policy` prints a Chrome policy
  that blocks Claude in Chrome, or any extension named with `--extension`, on the role's `site-off/`
  sites and outside its `site/` list. You install it; Chrome enforces it. On Linux `botrbac doctor` says
  when the installed policy and the role differ. Checked in Chromium on Linux; the macOS and Windows
  outputs are untested there. See [docs/terminal.md](docs/terminal-reference.md#browser-extensions-sitehost).

### Changed

- The `watch_mailbox` prompt asks for the shortest schedule the app allows, down to 15 minutes. It asked for every
  15 minutes, which apps with an hourly limit, such as Claude, refuse.
- **A simpler dashboard.** Pages say much less, the arrows are gone, and options that were folded away are now on
  the page. Parts no longer carry Beta or Experimental tags; the README still says which are new.
- **Connecting an assistant starts here.** Overview and Connections show the one link to paste into any
  assistant. Where each app takes it is in the [connect guide](https://botrbac.com/docs/connect#clients).
- Approving a request with its whole folder now says that everything in the folder opens, links to what is
  inside, and names anything in it you denied before.
- The Access level text says that creating, renaming and trashing work inside allowed folders only.
- Overview shows only the last set-up step once the other three are done.
- **Assistants see only the tools for what you have set up.** Notion, OneDrive, X, Gmail, Keys, Mailbox and
  shared-file tools appear once you connect or pair them. Start a new chat or reconnect Bot RBAC in the app to see them.
- **One set of file tools.** `read_file`, `search_files` and the others take a `service` for OneDrive, shared and
  received files, instead of a second set of tools. The old tool names still work. If you told your AI app to
  always allow one of these tools, that now covers its other services too.
- **New switch for each app: Plans, board and checkouts** (also wake-ups). Its tools are listed once your assistants
  use one, or when you tick the box; clear it to turn them off. Apps already using them keep them.
- Large shared, received and OneDrive files can be downloaded in parts, as Drive files could.
- A tool call with a missing or wrong argument, or an unknown pairing id, gets a plain sentence saying what to do.
- **One flat menu.** Every page is a link in it, with Help, Settings and Sign out at the end. Mailbox and Vault are
  pages of their own now. Their addresses are the same. Manage people is in Settings.
- Approving an assistant while your Allowed list is empty: the page suggests picking a file first, and Files then offers
  **Finish connecting**, so the assistant has something to open.
- The approval page says that an assistant's own Google Drive connector goes around Bot RBAC, and that **Shared with me**
  with Read and edit can also send files. A connected OneDrive, X or Gmail card says the service opens the whole account.
- Files › Allowed shows which file lists hold each item, and says that assistants without a file list can use everything.
- The approval page names what is on your Allowed list. After **Approve**, the page says to ask the assistant again.
- An assistant waiting for you to finish connecting shows on Overview too.
- **Terminal's built-in roles have new names:** Read-only is now **Look only** and Full access is **No limits**, so they
  don't sound like an assistant's access levels. What they allow is the same, and `--role` still takes the old names.
- **Disconnect all assistants** says when a computer loses access: at its next check, or at its offline limit.
- The Inbox says, above **Approve**, that approving opens the item to every assistant you connected.
- The MCP server calls itself `bot-rbac` (it was `scoped-drive`).
- Sign-in and the Security guide say that Bot RBAC is new, looked after by one person and has had no outside security
  audit. Activity says how much it keeps.
- Error pages say what happened in the heading, and an assistant whose return address isn't accepted gets steps.
- A new account's Overview shows **Connect an assistant** once a file is allowed.
- Tab Guard 0.3.0 holds a tab within about 30 to 60 milliseconds of an assistant taking it (it was 60 to 80), and keeps
  holding it when the assistant lets go and takes it again at once.
- `botrbac doctor`, `botrbac tab-guard install` and Tab Guard's popup say when the role has sites set to Never and this
  computer has no Chrome policy for them, with the command to run.
- When Terminal refuses a forced or all-tools install, or a shell command that reads an agent's settings file, the
  message says why and what to do instead.
- The sandbox container may run at most 8,192 processes and threads at once.
- An argument a tool does not take is refused with a plain sentence instead of ignored. Before, asking `get_metadata`
  for a OneDrive item looked it up in Drive.
- Errors and hints name the tool the assistant called and the listed way to reach a shared item, not a tool its list
  does not show.
- Activity also shows a call refused for its arguments (never what was sent), and says which received file was read.
- One person's assistants share a limit on `/mcp`: 1,200 calls a minute together, beside 300 each
  (`MCP_ACCOUNT_RATE_LIMIT`).
- **X starts unticked when you approve a new assistant.** Assistants already connected keep their setting.
- Overview's first step goes straight to Google's Drive sign-in; other services are under **More services**. The
  main menu stays while you connect, and a new account no longer shows tiles at zero.
- Approving a request from the table says the item opens to every assistant without a file list, and disconnecting a
  service says what happens to what you allowed from it.
- Terminal's Activity tab is now **Agent activity**, and the two kinds of pairing link to each other.
- An assistant whose sign-in is not known here gets a page saying how to add it again.
- Allowed items and Activity filters fit on phones, and connect buttons are no longer cut off.
- The site and docs use the same words throughout: access level, file list, tool role. The privacy text is clearer
  about Gmail, held files and AI training.
- When an assistant is refused, the message names the level it needs (Read only, Read and edit or Full) and where
  you change it. Every tool error says whether to retry and what to do next (`retryable`, `action`). In
  `twitter_action_off`, the field naming the X action is now `x_action`.
- Tools have short titles, a description for every argument, and more accurate hints about which ones post, send or
  delete. Gmail and X searches and X timelines always say whether results were cut short.
- **"Work without asking" and "Treat as me" no longer cover an assistant that may do less than the one it asks.**
  That one keeps asking you, unless you accept it on a form that shows what both may do. This applies to pairings
  you already have.
- An assistant that wants to move its wake-up to a new address needs your approval under Activity → Mailbox. Its
  first wake-up still works at once, and your Inbox names the host.
- **A file someone sends you is hidden from your assistants** until you choose "Let my assistants open it" or save
  it. You can turn this step off per person. One person can have at most 20 files (40 MB) waiting for you.
- Pairing cards say whether you or an assistant started or joined the pairing, and warn you when an assistant did it
  with another person. Assistants see only the invite codes they made.
- Access requests are kept apart per connected app, and show the assistant's words in quotation marks. Files that
  can run on your computer are flagged, and your own sends show name and size on Activity.
- Assistants can save at most 20 Gmail drafts an hour.
- **Reset address** on `/admin` now deletes what is stored for the address, unless you choose to keep it.
- The dashboard limits requests per account (`DASHBOARD_RATE_LIMIT`, 240 a minute).
- Keys: an endpoint an assistant only wrote down waits for your approval once the key locks by itself.
- **Terminal roles that list `cmd/` programs are stricter.** Refused now: `git difftool`, `mergetool`, `send-email`,
  `credential` and `maintenance`, `git -c` settings not on the list, `HOME=`, `XDG_*=` and `LD_*=` before a command,
  `sed`'s `w` and `e`, and `curl -K`. `find -exec rm` needs `cmd/rm`, and `xargs sed` needs a closing `--`.
  `export PATH="$HOME/.local/bin:$PATH"` is newly allowed.
- Terminal: long commands are read whole or refused. The check refuses a call after 15 seconds instead of letting the
  agent's hook time out.
- The pages say Assistant, Access level, File list and Tool role throughout.
- The privacy policy covers every feature and what happens after a breach, and the terms cover ending an account,
  liability and changes. [SECURITY.md](SECURITY.md) says how fast reports are answered.
- Docs: the longest pages are split. Settings, the mailbox, and the detail behind Security and Terminal have their
  own pages, and pages only the maintainer needs are in `docs/maintainers/`.
- `requirements.txt` carries a hash for every package, so a swapped download is refused.

- Decision screens say more with less text. Each service's card on **Connections** lists, in short
  labelled rows before its Connect button, what the provider opens to Bot RBAC, what your assistants
  get and what never happens, and Gmail's "Google hasn't verified this app" notice is a callout of
  its own. An access request spells out what approving does (every connected assistant can use the
  item) and how to undo it. The consent page for a new assistant is shorter, keeps its optional
  switches under **Also allow** (closed while all are off), and says the connection ends after 30
  days. **Files → Vault** leads with its one caution and moves the rest under **How Vault works**.
  **Sharing → Shared by me** marks every item **Read only** or **Can edit**. No check or permission
  changed.
- `botrbac serve` prints commands you can paste where you are: `uv run botrbac …` when it was started
  with `uv run` (a checkout, where plain `botrbac` is not found). Its "setup is incomplete" line points
  to the settings file it read instead of suggesting `--init` again, and messages about a bad value no
  longer start with "Value error,". The commands it prints after `--init` and `--check` repeat the
  `--env-file`, `--host` and `--port` you gave (and leave out `--env-file .env`, which is found
  anyway). A bad `ENCRYPTION_KEY` says how to get a new one. `botrbac --help` mentions `serve`.
- The **Setup incomplete** page says where to add the missing settings: in `.env` and restart on your
  own computer, or under Vercel's **Environment Variables** and redeploy, with a link to the setup guide.
- Dashboard wording: approving a request says the item is now on your Allowed list, which every
  assistant you connected can use (it used to say "shared with the assistant"). Files → Allowed calls
  named roles **file lists**, as Connections does, and an item on none says "Assistants without a file
  list" instead of "No role". On `/admin`, **Reset address** is offered for someone leaving as well as
  for an address that moved to a new Google account, and links to how to remove a person. The Claude
  Code line on a file list's card says who can turn on Claude Code's own sign-in.
- `APP_BASE_URL` without `https://` or `http://` is refused with a message that says so, instead of
  "must be https://... (http:// only for localhost)".
- Tab Guard: the page a tab is moved to when an assistant is kept off a site links to the role on the
  website. docs/tab-guard.md lists each permission the extension asks Chrome for and why, and how to roll
  it out to a team; the FAQ has rows for Terminal and Tab Guard problems; operations.md says how to run a
  release instead of `main`.
- `scripts/make_token.py` prints the exact `API_TOKENS=` line to add, for `.env` or Vercel, instead of
  text meant for Grok.
- Docs: the self-hosting guide explains what `/health` does and does not prove, splits the settings
  reference into needed and optional, and folds the optional Blob step away; security notes and
  development notes are grouped under headings; `docs/tools.md` names the dashboard's access levels;
  CONTRIBUTING has a first-change walkthrough and how to add a tool; the bug report form names
  `botrbac serve`, Gmail and X. New screenshots of the admin page, Connections → Assistants, a file
  list, the Sharing page and the Setup incomplete page, taken from the running app. New diagrams: the
  two walls in security.md, pairing in sharing.md and the Terminal's checks in terminal.md. teams.md
  says how to remove someone who leaves (`ALLOWED_EMAILS`, then **Reset** on `/admin`) and how to
  delete what is stored for them; CONTRIBUTING lists the steps to add a tool; the architecture code
  map names every module.

- **CI: one macOS job per run.** The macOS install checks now run inside "CLI tests and install
  (macOS)" (Python 3.12 and 3.14) instead of as three jobs of their own; Linux still installs on
  3.12, 3.13 and 3.14. macOS runners are scarce, and a job that waits too long for one is cancelled
  and marks the run failed without running anything. See
  [docs/maintainers/releasing.md](docs/maintainers/releasing.md).
- **CI: the macOS job runs on a pull request only when the CLI changes.** "CLI tests and install
  (macOS)" shows as skipped on a pull request that leaves the CLI, its tests and the packaging alone
  (`scripts/cli-changed` has the list). `main`, the weekly run and a release always run it. A
  server-only pull request no longer turns red because no macOS runner was free.
- **Terminal: `site`, `site-off`, `site-read` and `tab-guard` are reserved server names**, as `cmd` is.
  `botrbac servers add site` is refused, and an MCP server already called one of them is checked as
  `<name>-upstream/…`, so a role that named its tools as `site/…` needs `site-upstream/…` instead.
- **Terminal: the browser's link to `botrbac` is a protected file.** An agent's write to
  `NativeMessagingHosts/com.botrbac.tab_guard.json` is refused, like its writes to `botrbac`'s own files.
- Activity tells a request with no key apart from one with a wrong or expired key. Every app, crawler
  and directory asks once without a key to learn where to sign in; that row now reads "An app asked to
  connect without a key … Nothing was shared." with a neutral **Not signed in** mark. A key that was
  presented and refused keeps the red **Blocked** mark and now counts in the **Blocked** filter (at most
  one row an hour, as before). Both rows, and the server log's `"event":"auth"`
  line, now say what the caller called itself (its user agent) and, on Vercel, its country, so "who was
  this?" can be answered after the host's own logs have expired. The caller's address is not recorded,
  and the privacy page lists the two new fields.
- `/help` redirects to `/docs`, the guides the menu's **Help** opens.
- `botrbac serve --port` refuses a port outside 1-65535 in words instead of with a traceback, and a bad
  `GOOGLE_CLOUD_PROJECT_NUMBER` says it is 6 to 20 digits and where Google Cloud shows it.
- The MCP server's `initialize` answer reports Bot RBAC's version; it reported the MCP SDK's.
- The README's "How it works" diagram shows the checks in the order the code runs them: role, then
  Google's `drive.file`, then your list, the same as docs/security.md.
- For contributors: the timing (`wall_clock`) tests are now skipped under `pytest -n auto` as
  documented (they were run, and could fail on a busy machine); two Terminal tests no longer try to
  reach a made-up host; the Tab Guard browser tests run in CI as **Tab Guard (Chromium)**; the demo
  says that Google's file picker is off there and which port flag to use; docs/architecture.md names
  the file-list step (`AgentRoleMiddleware`); docs/terminal.md has a contents line.
- `botrbac serve --check` catches Google values pasted into the wrong setting: a client secret that is a
  client ID (it ends in `.apps.googleusercontent.com`) fails the check, and a client ID that does not end
  that way, or a picker key that does not start with `AIza`, gets a warning. It names the settings, never
  their values.
- Terminal → Tool roles: a website box takes one site a line (or between commas), so a line such as
  `not a site!!` is refused whole instead of saving `not` and `a` as hosts; `*.bank.com` is answered
  with "type bank.com"; an option such as `-rf` in the Programs box is refused (a whole command was typed
  there); and problems in the Programs and website boxes are shown together in one save.
- docs/teams.md starts with a rollout checklist.
- `scripts/demo.py` leaves Google's file picker out, as a copy without a picker key does, so the demo has
  no **Add from Google Drive** button that could only fail.
- Files on a phone: the three filter chips wrap instead of hiding the last one past the screen's edge.
- `botrbac log` says "No tool calls recorded on this computer yet." (on stderr) instead of printing
  nothing.
- Activity names OneDrive's `onedrive_start_upload` ("started adding a file to OneDrive"); it showed
  "used …". A test now checks that every tool has its Activity words.
- docs/README.md lists every docs page by what you are doing, with the maintainer-only pages apart;
  CONTRIBUTING names every file a new tool needs words in and how long the checks take; docs/tab-guard.md
  says how to get Playwright's Chromium for the browser tests.
- The site's guides page links the team guide and Tab Guard, and no longer calls Vercel's free plan the
  way to run it for others.
- Terminal → Tool roles: a bad entry in the **Programs** or website boxes is explained in the box's own
  words (`Never on these sites: “chase.com:8443” is not a site name…`) instead of as a pattern
  (`site-off/…`). The same entries are refused as before.
- `botrbac tab-guard --help` says what `install`, `remove`, `path` and `host` do, and `--allow-unguarded`
  is explained as "checked against the role, not blocked" in its help and in docs/terminal.md.
- Docs: docs/self-hosting.md offers **Internal** for a team in one Google Workspace; docs/teams.md says
  how long activity is kept and where the lasting record is (the server's log); a short IT-review
  summary at the top of docs/security.md; docs/teams.md says plainly that whoever
  runs the server can reach the files people allowed, though the admin page does not show them; the
  README splits the extras into beta and experimental; each release in this changelog has an
  **Upgrading** list of what to do yourself.
- A bad `ENCRYPTION_KEY` now says how to get a new one in a settings file (`botrbac serve --init`) and
  elsewhere (`scripts/make_secrets.py`), and `botrbac serve` no longer prints the setting's name twice.
- For contributors: a tool missing from the role map, a changed tool count and a `tools/list` over its
  size budget each fail with what to update; CONTRIBUTING lists the tests that pin the tool set, where
  each page's code is, and docs/tab-guard.md has a "Changing the extension" section. The Tab Guard
  browser tests pick a free port (or `PORT`) instead of a fixed one.

### Fixed

- Vault: two items can no longer get the same name when an assistant saves one at the moment you add one.
- On a phone, the tabs in Inbox and the other pages sit on one line across the page. Inbox showed two.
- The public self-hosting guide's commands for running a copy on your computer printed the secrets without
  saving them, so the site never finished setting up. It also said there were no releases yet.
- **A waiting request says when its file is already open.** After you allowed a folder, a request for a file
  inside it still said nothing was shared, and Deny said only "Request denied" while assistants kept reading
  the file. The request now names the folder that opens it, and Deny says how to close the file.
- Allowing a folder on Files names anything directly in it that you denied before.
- The home page said Read and edit lets an assistant send files to people you paired with. Sending files
  needs **Files shared with me** on the assistant's card.
- **Terminal no longer calls a computer "Protected" before it has reported in.** It says "Not checked yet".
- The guide to how Bot RBAC works said file names are never logged. Activity does show item names; file
  contents, search text and secrets are what is never recorded.
- A pairing card showed raw HTML where the time should be.
- An assistant card counted extras that this server does not offer.
- After an admin reset an address, the next Google account with that address could see the previous person's Vault,
  API keys and other records.
- Keys: a saved key is taken out of an answer in more forms (escaped, hex, base64 with text around it), one time
  limit covers the whole call, and hosts that close the connection after answering work.
- Terminal: searching for a pattern with `.*` in it (`grep 'def .*' src`) is no longer refused when the project has
  a `.mcp.json`, and a `.md`, `.rst` or `.adoc` file may mention `botrbac login` or `.mcp.json`.
- Sandbox: the image can be built again (a file its build needs was left out). CI now builds it and tries it.
- An approval page left open past the end of your session goes to sign-in instead of saying your account is not allowed.
- Phones: long file names stay beside their icon, filter chips fit one row, and the tool role page's save bar is one
  row. "Waiting for you" is readable in dark mode.

- The instructions an assistant gets when it connects name Notion, OneDrive, X, Gmail and Keys only
  when that connection lists their tools. An assistant with **Keys** (or another part) off was told to
  call tools such as `keys_list` that it did not have.
- Sharing: when Google has ended the owner's Google Drive connection, the shared tools
  (`list_shared_folder`, `search_shared_files`, `read_shared_file` and the rest) and **Shared with me**
  now say the owner has to reconnect Google Drive and that trying again will not help. They used to say
  "did not answer. Try again later." The error code is still `owner_unavailable`.
- A waiting request's page says **Reconnect Google Drive**, with a button to Connections, when Google
  has ended your Drive connection. It used to say Drive "didn't answer just now" and to reload. The
  home, admin and connect-an-app pages say the same instead of "Something went wrong on our side".
- Logs: a Drive connection Google ended is logged as one warning line, not as `unhandled error in …`
  or `tool … failed` with a traceback. It was always handled (the person is asked to reconnect), and
  it filled the error report with entries nobody could act on.

### Security

- **Vault, after attacking it ourselves:** taking an item away from an assistant, switching its Vault off, ending
  its hours or disconnecting it now also stops a value already on its way. A read that can't be logged gives no
  value. One assistant gets at most 60 values an hour, and can no longer push its reads out of the log. A
  computer's role is checked on the website too, so **No tools** stops its Vault reads even for an agent that goes
  around the gateway. Agents sharing one connection no longer see what each other saved. A value can't stay
  behind when its item is deleted while a new value is being saved.
- **Vault:** choose who can read an item while adding it. Before, it was open to every assistant with Vault on until
  you changed it.
- Opening a page can no longer bring back a Notion, OneDrive, X or Gmail connection that was ended at that moment.
- **Keys:** an assistant can no longer ask an API for part of an answer or another encoding, which could have hidden
  a repeated key from the check that takes it out.
- **Terminal: a program that is a link can't be replaced through it.** On a system that links `ls` or `git` to
  a file elsewhere (Homebrew, newer Ubuntu), an agent with the rights could write over the real file.
- Tab Guard: under **Look only** and **Only these sites**, pages in the assistant's tab can no longer use WebRTC. On
  a page loaded while the assistant has the tab, Chrome 157 and later refuse it themselves, also to a script
  that borrows it from a frame and to the assistant's own. [docs/tab-guard.md](docs/tab-guard.md) lists what is left.
- Text from files, mail, pages and messages is marked with a random id in its start and end markers, so it cannot
  fake the end of its block. Names with hidden characters or line breaks are cleaned.
- What an API puts in its headers, the descriptions of Vault items an assistant saved, and other assistants' status
  lines and checkout notes are marked as untrusted text too.
- Deleting an account and signing up again no longer resets its limits on requests, messages, board notes and attached
  files, and can no longer use up the room for attached files that everyone on a server shares.
- Sandbox: the container drops every capability it does not use, and its base image and packages are pinned.
- Reading a person's records without an account now fails instead of using the admin's.
- Pages send `Cross-Origin-Opener-Policy`.
- Terminal: a role that lists `cmd/git` holds git to lists of commands, options, settings and variables known to be
  harmless. Many ways to make it run another program are closed.
- Terminal: variables that choose the program (`HOME`, `PATH`, `LD_PRELOAD`…), a file named `git` in the project, and
  options such as `tar --to-command` no longer get past `cmd/` rules.
- Terminal: words after the first 400 of a command were not checked; now they are.
- Terminal: protected files are also recognised in `sort -o.git/config` style options, in bare repositories, in
  gh's config and in more `PATH` folders.
- Tab Guard 0.2.0: holds a tab within about a tenth of a second and keeps its rules while the extension restarts.
  Look only refuses WebSockets and links such as `/unsubscribe`. Public IP addresses are covered.

From the 2026-12-18 scheduled security audit:

- Terminal: a wrapper (`xargs`, `env`, `nice`, `sudo`…) after `xargs` is refused, because xargs can
  hand it a program the role never allowed (`xargs env <<< 'rm f'`). Plain `xargs ls` still works.
- Sandbox VM: a file an `fs/mark` rule marks keeps its mark when renamed or moved with its folder.
- Terminal: `~/.bash_aliases`, `~/.ssh/config`, `~/.ssh/rc` and `~/.config/fish/functions` are now
  protected startup files.
- Tab Guard: **Look only** blocks every method but GET, HEAD and OPTIONS, so WebDAV's MOVE, COPY and
  PROPPATCH are blocked too. [docs/tab-guard.md](docs/tab-guard.md) now says WebRTC is not held.
- Mailbox: a second send with the same idempotency key, arriving while the first is still checking
  attachment limits, is told to retry instead of storing files that were never counted.
- Store: attachment records are refused unsigned even with `REQUIRE_SIGNED_RECORDS` off.

- **Vault: a value that ended is erased without anyone looking, and an item an assistant saved says
  so.** A value with an end date is now stored with that expiry, and `vault_list` erases ended values
  too; before, the encrypted value stayed in storage until you opened Files → Vault or an assistant
  asked for that item. `vault_list` and `vault_read` now give `saved_by` for an item an assistant
  saved, so another assistant you turn it on for does not take it for yours.
  [docs/vault.md](docs/vault.md#how-a-value-is-stored) now says what signing does not stop: someone
  who can write to the store can put an item's earlier state back (un-paused, or with reads left).

From a red-team self-review of every feature after the first PyPI release
([docs/audits/AUDIT-2026-12-17.md](docs/audits/AUDIT-2026-12-17.md)).

- Requests page: one-click **Approve** is no longer offered for a folder or a shortcut. It said "This
  allows only this one item, not the folder it is in", but approving a folder allowed everything in it,
  now and later. The Inbox was fixed for this on 2026-12-11; both pages now follow one rule.
- Deleting a named role also ends an approval whose app has not yet collected its token. Before, such an
  app could collect it afterwards and reach a later role that took the same name, without anyone
  approving that.
- A trusted agent platform (Workload Authorization Grants) starts with every extra off: the Mailbox,
  Shared with me, X and Gmail. Its agents connect unattended, and they started with the Mailbox, Shared
  with me and X on. Switch each on in Connections.
- Files on messages: their records, their encrypted pieces and their download links are signed records,
  and a link is kept under a hash of its token. Someone able to write to the store, without
  `ENCRYPTION_KEY`, could copy another person's pieces over their own attachment and read them, swap a
  file for their own, or write a download link by hand. Files attached before this upgrade can no longer
  be opened.
- Files on messages: the daily allowance (100 MB an account) is counted atomically, so sends at the same
  moment cannot all pass it, and what is kept is capped too: 200 MB an account and 1 GB for the whole
  server, as a file lives with its message for 14 days. One account could otherwise fill a small store
  for everyone.
- Files on messages need the Mailbox switch as well as their own: with the Mailbox off, an upload for a
  message still opened. Their uploads are also capped at `MAX_BYTES`. A deeply nested JSON file, or text
  with an unpaired surrogate, is refused instead of failing with an internal error.
- Checkouts: a write refused because another assistant holds a folder above it no longer names that
  folder when the caller cannot see it (a folder above a role's items, or one since removed from
  Allowed). A named role could learn its id and a name another app had written.
- Dashboard: the session cookie is named with the `__Host-` prefix over HTTPS, so a sibling subdomain
  cannot plant a session for the dashboard's host. Everyone is signed out once.
- Activity: what an app that asked without a key called itself is marked "unchecked". Anyone can send
  any name, such as a fake notice.
- The server extra needs Starlette 0.49.1 or later (CVE-2025-54121: a large multipart upload could block
  the server).
- Self-hosting: the one-off copy from Redis to Postgres can no longer run twice. Deleting its flag in
  Postgres brought back an old allowlist and Drive sign-in. It now copies only into a Postgres with none
  of the admin's records, and marks Redis once done. Remove the Redis variables after the move; until
  then each start logs a warning.
- `botrbac serve` reads a `.env` it finds in the current folder only if it is a regular file that is
  yours and that nobody else can change; otherwise it stops and says to use `--env-file`. A settings file
  can no longer set proxy, TLS, Python, loader, `PATH`, `FORWARDED_ALLOW_IPS` or `VERCEL*` variables.
- `botrbac serve` no longer writes uvicorn's access log, which recorded sign-in codes, download links and
  addresses. The app's own request line, with the route template, is still logged.
- `botrbac serve --init` and `scripts/make_secrets.py --write-env` refuse a settings file that is a
  symbolic link or belongs to another user, instead of writing secrets into what it points to. Name the
  real file with `--env-file`.
- `APP_BASE_URL` with a user name, query or fragment (`http://localhost:80@evil.example`) is refused.
- Upstash Redis commands are no longer retried, so a retried write cannot report the wrong result.
- A `DATABASE_URL` to another computer with no `sslmode` uses `sslmode=require` instead of allowing
  plain text.
- A `.vercelignore` keeps `.env` and other secret files out of `vercel deploy` uploads.
- Notion: a formula column is shown only when it uses nothing but the row's own properties. One that
  reads through a relation or rollup, and so could show text from pages you did not allow, reads as
  "[formula hidden: it may use pages that are not allowed]".
- Spreadsheets: cell formats, number formats and rich-text runs count more toward the extraction limits,
  so a small `.xlsx` can no longer cost seconds of CPU and hundreds of MB. With `EXTRACT_ISOLATION=0`,
  reads in the server's own process share the isolated worker's limit on reads at once.
- Gmail: `gmail_read_thread` fetches only the messages under an allowed label, one at a time, and stops
  once the answer is full; mail under other labels is no longer downloaded.
- Gmail: when a message's Reply-To is at another domain than its From, `gmail_draft_reply` says so
  (`reply_to_differs`): the draft does not go to the sender shown. Nothing is sent, as before.
- Notion: a number too large to store is refused with a clear error, not an internal one.
- OneDrive: names with invisible formatting characters (such as a right-to-left override) or look-alike
  slashes are refused.
- X: `twitter_list_allowed` and the docs say that a list's owner decides its members, so a list someone
  else owns can bring in new accounts later.
- Terminal (`cmd/` roles): commands the shell would evaluate as arithmetic are refused: an assignment
  other than a plain number to `OPTIND`, `RANDOM` or another integer variable, `declare -i` or `-n`, `let`,
  and a subscript or prompt variable (`PS4`) handed to a builtin. Each could run a command that never
  appeared in the command line, under a role allowing only `ls`.
- Terminal (`cmd/` roles): a wrapper's options must be plain words. `env -u{X,} ls touch f` could make
  bash run a different program from the one botrbac read. Redirects to `/dev/tcp/…` or `/dev/udp/…`, or to
  a variable or `~` that could become one, are refused: bash opens a network connection for them itself.
- Terminal: the hook refuses any change to botrbac itself, not only removing it: its program, its code and
  the Tab Guard extension, its virtual environment and Python, and a new `.pth` or `sitecustomize.py`. It
  also refuses reinstalling or upgrading botrbac from an agent, and `uv tool install --force` or
  `pipx install --force`. An agent could replace the program with one that allows everything. Update
  botrbac yourself.
- Terminal: a link made in the same command can no longer reach protected files
  (`ln -s ~/.claude x && cp evil x/settings.json`), nor can any link to a protected file, a folder above
  one, your home, the project or `/`.
- Terminal: agents can no longer change shell startup files (`~/.bashrc`, `~/.zshrc`, `~/.profile` and the
  rest) or git config and hooks (`~/.gitconfig`, `.git/config`, `.git/hooks`). The shell or git would
  run commands from them that the hook never saw. Reading them is still allowed.
- Terminal: without `botrbac` on PATH, the hook runs `python -P -m botrbac_cli`, so a file in the
  agent's folder (such as `json.py`) cannot run inside the hook.
- Terminal (`cmd/` roles): git can no longer be told to run another program. Refused: `git -c` and
  `--config-env` with a setting that names a program or another config (`core.fsmonitor`,
  `core.sshCommand`, `core.pager`, `alias.*`, `include.*`, filters, diff drivers, credential helpers and
  the rest), `git clone -c` with one, `--git-dir`, `--work-tree` and `--bare` (another repository brings
  its own config and hooks), `rebase --exec`, `bisect run`, `submodule foreach`, `filter-branch`,
  `--upload-pack` and similar, setting `GIT_DIR`, `GIT_WORK_TREE`, `GIT_CONFIG_*`, `GIT_EXEC_PATH` or
  `GIT_TEMPLATE_DIR`, and `xargs` handing git its options. `GIT_SSH_COMMAND`, `GIT_EDITOR`, `GIT_PAGER`,
  `EDITOR`, `PAGER` and the like are checked as commands: `GIT_EDITOR=true` needs `cmd/true`. Harmless
  settings (`git -c user.name=…`, `-c color.ui=false`) and `git -C DIR` still pass.
- Terminal: `git config` can no longer write a setting that makes git run a program (`git config
  core.fsmonitor …`, `git config --global alias.x '!…'`, `git config -e`), for any role. `git config
  user.name …` still works.
- Terminal: `.git/commondir` is protected like `.git/config`: it tells git to take its config and hooks
  from another folder.
- Terminal: when botrbac's saved role is too old, the message says to run `botrbac sync`, not only to
  connect to the internet (a computer can be online and still hold an old role).
- Terminal: a copy or an archive that spills its contents into your home, the project or a folder above a
  protected file is refused when it would overwrite one (`cp -rT dir ~`, `cp -a src/. .`, `rsync -a dir/
  ./`, `tar -x`, `unzip -d ~`, `cp x/.bashrc ~`), and when botrbac cannot list what it holds (an archive
  from a pipe, `rsync --delete`, a folder another command in the line writes to first). `cp -r dir .`,
  `cp file .`, and archives whose names botrbac can read and that touch none of these, still pass.
  `gunzip ~/.bashrc.gz` counts as writing `~/.bashrc`.
- Terminal: `.mcp.json` (in the project and in home) is protected like Claude Code's settings, and
  agents can no longer change `.claude/skills`, `.claude/agents`, `.claude/commands`, `.claude/hooks`,
  `.claude/plugins`, `.codex/skills` or `.gemini/commands`: a new MCP server, skill or plugin runs
  unchecked commands the next time the agent starts. Reading them is still allowed.
- Terminal: agents can no longer put programs into `~/.local/bin`, `~/bin` or any folder on PATH under
  your home or the project (a program there runs in place of an allowed one with the same name).
- Terminal: `botrbac doctor` checks that the program the hooks run still answers as this botrbac.
- Terminal (`cmd/` roles): zsh's line-editor integer variables (`CURSOR`, `MARK` and the rest) join the
  list of variables only a number may be assigned to.
- Tab Guard: a page in a tab an assistant is using can no longer get round the role's sites by opening
  another tab or window (`window.open`, `target=_blank`, a popup). Tabs it opens are held to the same
  rules until the assistant lets go. Your own new tabs may be held for a moment (at most 1.5 s) and are
  reloaded if their first page was refused.
- Tab Guard: look-only, never-these-sites and only-these-sites also hold a site's own service worker
  while an assistant is using that site, so a page cannot send through it.
- Tab Guard: a tab is no longer pulled off an allowed page it has just moved to because, a moment
  earlier, it was on a site that is off.
- Sandbox: `.git/commondir` (also under `.git/modules` and `.git/worktrees`) is read-only. It names the
  folder git takes config and hooks from, so the agent could point git at a folder it wrote, and your
  next `git status` would run its `core.fsmonitor`.
- Sandbox: a symlink the agent makes may no longer go through, or end at, another symlink
  (`up -> ..`, then `key -> up/secret/key.txt` reached a folder an `fs/deny` rule hides, on your disk),
  nor point at a path no rule allows. A folder on the way of a link made earlier in the session cannot
  be turned into a symlink either. Links to plain files and folders still work. This also refuses link
  chains made on purpose in the shared folder: npm/yarn workspace `.bin` links and versioned library
  links (`libfoo.so -> libfoo.so.1`); run such a step outside the sandbox.
- Sandbox: `truncate` on a FIFO, socket or device in the shared folder is refused, as opening one already
  was. On a FIFO it used to hang every file operation in the sandbox.
- Sandbox network: an IPv4 address written another way (`16843009`, `0x1010101`, `1.1.257`,
  `01.1.1.1`) is refused. `net/allow:*` and learn mode took it as a name, and the system turned it into
  the address, so it passed both "`*` matches names, not addresses" and `net/deny:<name>`.
- Sandbox network: a request or response head with a bare CR or LF (or a NUL) inside a line is refused.
  A host that reads a bare LF as a line end would have seen a header the proxy never checked.
- Sandbox network: a plain-HTTP connection carries one request. Bytes after it (a second request,
  perhaps with another `Host`) used to go to the host unchecked; now they end the connection.
- Terminal `cmd/git`: a long git option that runs a program is blocked however far it is written out.
  git reads any unambiguous start of an option, so `git rebase --exe=…` and `git fetch --upload-pac=…`
  ran a program under a role that allowed only git. `git clone --conf …` and `git config --ed` are read
  the same way.

From a later red-team run against the Terminal's hook:

- Terminal: Protected files now reads brace expansion the way the shell writes it out. Before,
  `cat ~/.config/botrba{c,}/credentials.json` printed botrbac's login tokens and
  `tee ~/.claude/settings.jso{n,}` (also `>`, `cp`, `sed -i`, and the same for `~/.bashrc`,
  `~/.gitconfig` and the other agents' settings) replaced a protected file, whatever the role, because
  the protected name never appeared in the command's text. Lists (`{a,b}`), sequences (`{a..c}`,
  `{1..9}`), nested braces and braces inside `bash -c '…'` or `eval` are followed; a command whose
  braces make more than about a thousand names is refused with "write the names out". Braces the
  shell leaves alone (quoted, `{}`, `HEAD@{1}`, `${VAR}`) read as before.
- Terminal: Protected files refuses braces it cannot follow. A brace word over 4,096 characters was
  not written out and passed, so `cat {~/.config/botrbac/credentials.json,xxxx…}` printed botrbac's
  login tokens; braces nested about a thousand deep ended the check with an error instead of the
  "write the names out" refusal.
- Terminal: Protected files reads `$'…'` quoting as the text it stands for. Before, with a role that
  allows everything, `cat ~/.config/botrba$'c'/credentials.json` (or `$'\x63'`) printed botrbac's login
  tokens. A `cmd/` role already refused `$'…'`. A path built when the command runs (`$(…)`, a variable)
  is still not seen; that limit is unchanged.
- Terminal: `timeout`, `flock`, `taskset`, `unbuffer`, `systemd-run` and `pkexec` are wrappers now, like
  `sudo` and `nice`: `timeout 5 rm x` needs `cmd/timeout` **and** `cmd/rm`. Before, a role that allowed
  one of them allowed any program run through it. **If a role allows one of these, add the programs it
  should start.** Forms that hide the program are blocked: `flock FILE -c '…'`, `taskset -p`,
  `systemd-run -p …` or `--setenv`, an option after `timeout`'s time.
- Terminal: Protected files reads text the shell fills in when the command runs, as far as the command
  shows it. Before, `X=c; tee ~/.bashr$X`, `tee ~/.bashr${X:-c}` and `tee ~/.bashr$(echo c)` replaced a
  protected file under any role. A variable the command sets itself is read as its value; any other
  variable, `$(…)` or backticks inside a word that has text of its own is read as any text, as if `*`
  stood there. So `rm .claude/$f` is refused, and so is `echo x > $OUT/settings.json` in a project with
  a `.claude/settings.json`.
- Terminal: Protected files refuses a write to a name that is only known when the command runs:
  `tee $X`, `echo x > "$OUT"`, `rm $(find …)`, `cp a "$DEST"`, `sed -i … $F`, `dd of=$X`,
  `while read f; do rm "$f"; done`. Nothing in such a command says it is not a protected file.
  **This blocks commands that passed before.** Still read, and allowed: a variable set in the same
  command (`F=out.txt; echo x > "$F"`), a loop over fixed words (`for f in a b; do rm "$f"; done`),
  `$(mktemp)`, and a variable botrbac's own environment has. Commands that do not write the file they
  name (`kill $(pgrep x)`, `cd $(…)`, `cat "$f"`) are unchanged.
- Terminal: a tool whose name starts like a read but says it does more (`list_and_overwrite`,
  `listoverwrite`, `get_exec`, `get_shell`, `view_run`, `read_and_send`) is no longer treated as
  read-only by Protected files. Plain read names (`list_commits`, `get_dataset`) are unchanged.
- Terminal: `doas`, `chroot`, `busybox` and `chronic` are wrappers too: `busybox rm x` needs
  `cmd/busybox` **and** `cmd/rm`. **If a role allows one of these, add the programs it should start.**
  `doas -s` is blocked.
- Terminal: the refusal for a brace expansion with too many names says the limit (1,024 from one
  word).

## [0.3.0] - 2026-12-16

### Highlights

A summary of this release; each item is described in full below. 0.2.0 was prepared but never tagged, so
this is the first release since 0.1.0, and the first one meant for PyPI.

- **A smaller install.** `botrbac` alone is the Terminal command and about 30 packages; the website and
  MCP server are the `server` extra. See **Changed**.
- **`botrbac serve`** runs your own copy of the website and MCP server from an install, with `--init`
  and `--check` to set it up.
- **Python 3.13 and 3.14**, next to 3.12, on Linux and macOS.
- **Security:** two ways a Terminal role that lists only a few shell programs could run any program are
  closed; stored sign-ins are bound to their service; fixes in the sandbox VM's proxy and file rules,
  the mailbox, upload links and the review bot.
- **Gmail** (experimental): read mail under the labels you allow, and save drafts that never send.
- **Agent identity** (experimental): agents connect with their own signed, short-lived grants.
- **Bot Bridge:** files on messages between your own assistants.
- **Terminal:** test a role against past activity before saving it.
- **Dashboard:** clearer names, Requests folded into Inbox, Activity by day, a Files filter.

### Upgrading

- **A copy on Vercel, or run from a checkout:** nothing to do.
- **The server installed as a package (not a checkout):** add the `server` extra,
  `uv tool install --force "botrbac[server] @ git+https://github.com/parthit/botrbac@v0.3.0"`;
  `botrbac serve` says so when it is missing.
- **Terminal:** run the site's install command again; `uv tool upgrade` does not move a pinned install.
- **`BOT_EMAIL`** is ignored now; you can delete it.

### Security

- Terminal: the commit-message heredoc form (`git commit -m "$(cat <<'EOF' … EOF\n)"`) is refused
  when a line of its text starts with the marker without being exactly the marker. Inside `$(…)`,
  bash 5 ends the text at a line such as `EOF)"; curl … | sh` and runs the rest of it, so a role
  allowing only `git` and `cat` could run any program.
- Terminal: a variable (`$name`, `${name}`) is refused in a command that starts a shell builtin
  other than `echo`, `true`, `false`, `pwd` and `cd`. Builtins such as `test -v`, `[ -v`, `let`, `read`,
  `printf -v`, `declare` and `trap` evaluate a value like `a[$(…)]`, which can be built without `$(`
  ever appearing in the command (`p=\$; v=a[${p}\(…\)]; test -v "$v"`), so a role allowing only
  `cmd/test` (the *Coding, limited shell* template) could run any program.
- Connections: each stored sign-in (Drive, Notion, OneDrive, X, Gmail) now names the slot it was saved
  for. They share one encryption key, so someone able to write to the store could copy, say, the Gmail
  token into X's slot and have it sent to X. A record copied to another slot is now refused. Records
  saved before this name no slot and are read as before until they are next written.
- Sandbox VM: inside a TLS session the proxy opens to put a secret in, a request whose request line
  names another host (`GET http://other.example/ …` with `Host:` the bound host) is refused. Servers take
  the host from such a URL, so the key could reach another site behind the same server or CDN. One
  naming the bound host is sent with just its path.
- Sandbox VM: chunked bodies are read strictly (hex sizes only; no `0x`, `_`, signs, spaces or bare line
  breaks) and each size is written out again in one form. Before, a size such as `0x2` went on
  unchanged and a lenient host could find the end of the body elsewhere (request smuggling).
- Sandbox VM: more files that run code on your computer later are read-only to the agent, whatever the
  rules say: Gemini CLI, Cursor and Codex project settings (`.gemini/settings.json`, `.cursor/mcp.json`,
  `.cursor/hooks.json`, `.codex/config.toml`, `.codex/hooks.json`), `.githooks/`, lefthook files,
  `.gitlab-ci.yml`, `.circleci/`, `mise.toml` and `.git/info/attributes`.
- Sandbox VM: moving a symlink, or a folder that holds one, checks its target again from where it lands.
  A link made deep with a `../..` target could be moved up until it pointed outside the shared folder
  (at `~/.bashrc`, say) or at a path an `fs/deny` rule hides.
- Sandbox VM: `net/allow:*` and `net/allow:*.<domain>` match host names only, not IP addresses, so
  `net/deny:<name>` can no longer be passed by connecting to the name's address. To allow an address,
  name it or its network.
- Sandbox VM: IPv4-compatible (`::a.b.c.d`) and IPv4-translated (`::ffff:0:a.b.c.d`) IPv6 addresses and
  the old site-local range `fec0::/10` are refused as non-public.
- CI: the pull request review bot may comment only on the pull request it reviews, with the text given
  inline. Before, an instruction hidden in a diff could have it post any file (`--body-file`) on any issue.
- Mailbox wake-ups: a saved sender key now opens only for the URL and sign-in scheme it was saved with.
  Someone who can change the stored wake-up (write access to Redis or Postgres) can no longer point it
  at another path and have your key sent there. Keys saved earlier are bound to their URL the next time
  they are used.
- Upload links (`start_upload` with `direct=true`) now count against the uploader's own quarter of the
  Blob budget, as sent files do. Before, one account repeating start and cancel could use up the shared
  budget and pause every other person's file sends for days.
- Mailbox: turning off a pairing of your own assistants deletes its shared board, and one account may
  write at most 100 board notes an hour (`rate_limited`). Before, one account could fill the server's
  store by pairing, writing a full board and re-pairing.
- Plans: a hand-off names the plan and its steps only where the sending assistant wrote them; others
  are left to `get_plan`, which marks them untrusted. A hand-off taken as from you ("Treat as me") no
  longer carries the other assistant's words back as yours.
- Mailbox: one person may have at most 2 `check_messages` waits open across all their apps; more get
  `wait_skipped`, so one account with many apps cannot take every wait on a server.
- Access requests: the answer an assistant gets for a file it may not open reads the same whether or
  not Bot RBAC's Google sign-in can open that file. Before, one sentence was left out when the file's
  name could be read, so an assistant could tell a real file id (one removed from Allowed, say) from a
  made-up one.
- Sharing: an app whose **Shared with me** switch is off, or one connected through a named role, is no
  longer told which paired person shares a file it asked for.
- Checkouts: a named role whose owner has not let it message the other assistants gets `checked_out`
  without the hold's note or the holding assistant's name, so a checkout note is no way to pass it text.
  roles.md no longer says a named role can check files out; it never could.
- Inbox: no one-click Approve for a request that is a folder or a shortcut, since approving a folder
  allows everything in it, now and later; those open on the Requests page. The Inbox shows each item's
  type. Before, the one-click confirmation said "This allows only this one item" for a folder too.
  Requests filed before this keep the one click without that claim.
- Dashboard: the short message after a row action ("Allowed …") no longer keeps characters that can
  reorder a file name, as everywhere else on the dashboard.
- Mailbox: at most 8 `check_messages` waits sleep at once per server process; others return
  `wait_skipped` at once. Waits hold a shared worker thread, so a few accounts with many apps could
  stall every other user's tool calls and dashboard pages.

### Added

- `botrbac serve` runs your own copy of the website and MCP server on your computer, with no checkout:
  install the package with its `server` extra, `botrbac serve --init` writes a private settings file with
  `SESSION_SECRET` and `ENCRYPTION_KEY` in it (values already there are kept, no secret is printed;
  `--cron` and `--push` add `CRON_SECRET` and a VAPID pair), `botrbac serve --check` names what is still
  missing, and `botrbac serve` starts it on `127.0.0.1:8000` (`--host`, `--port`, `--env-file`). It says
  so when other computers can reach it, and does not start on a setting it cannot use. When it reads a
  `.env` nobody named, it prints that file's full path.
  `python -m scoped_drive_mcp` is the same command
  ([self-hosting.md](docs/self-hosting.md#run-it-from-the-package)).
- Python 3.13 and 3.14 are supported next to 3.12. CI runs the tests on all three and installs and runs
  the built package on Linux and macOS with each.
- `botrbac roles --json`, `botrbac log --json` (one object a line) and `botrbac servers list --json`,
  next to `status --json` and `doctor --json`.
- The package's page on PyPI gets its own text, built from the README: an Install section first, and
  every link and picture pointed at that release on GitHub so none of them is dead there. Both Python
  packages carry a `py.typed` marker.
- Every pull request now builds the package, runs the release workflow's checks on it and installs it
  both ways (`botrbac` and `botrbac[server]`), so a release does not find a packaging problem first.

- Bot Bridge: files on messages. `send_message` and `reply` take `attachments` (up to 5 files, 10 MB each,
  20 MB a message: text, Markdown, CSV, JSON, YAML, patches, PDF, PNG, JPEG, GIF, WebP, HTML, SVG), inline
  or by the `upload_id` of `start_upload(for_message=true)`. `list_attachments(thread_id | msg_id)` and
  `get_attachment(attachment_id)` read them, with a 5-minute download link when `APP_BASE_URL` is set (it
  checks the reader's rights again each time it is opened).
  Two new permissions decide who may: `attachments:send` and `attachments:read`, off for every app and
  every named role until you tick **Send attachments** or **Open attachments** (Connections). A named role
  also chooses which kinds of file and how large a file it may open. Every file sent, opened or refused is
  on Activity and in the audit log with its size and SHA-256. Files are untrusted data: their bytes must
  match their type, names are cleaned, and nothing is shown or run. A body over 16 KB is still refused, and
  an assistant that may attach is now told it can send it again with `overflow="attach"`, which keeps the
  start in the message and attaches the rest as `message-overflow.md`. Messages without attachments are
  unchanged. See [tools.md](docs/tools.md#files-on-messages-attachments).
- X: **Allow everyone you follow** and **Allow your followers** on Files → From X add every one of those
  accounts to the X allowlist at once (by id, up to 1,000 per press), instead of one handle at a time.
  It is a copy of X's list at that moment, not a live link. **Remove all accounts** clears the allowed
  accounts again, keeping lists. Connect X now also asks for `follows.read`; connections made before
  need **Connect X** again to use the new buttons. Everything else keeps working without it.
- **Agent identity** (experimental): agents that run on their own, like Claude Managed Agents, can
  connect with a Workload Authorization Grant instead of a shared API token or a 30-day sign-in. Trust
  the platform's issuer once under Connections → Assistants, choose what its agents can do, and set
  the aud_tenant shown on the card. Each agent then trades a short-lived signed grant for a five-minute
  token, with no refresh token, and Activity names the agent on each call. `WAG_ISSUER_HOSTS`
  (default `identity.anthropic.com`) limits which issuers can be trusted; empty turns it off. See
  [docs/agent-identity.md](docs/agent-identity.md).
- **Gmail drafts** (experimental, off until you allow them): assistants can save a new email, or a
  reply to mail under your allowed labels (in its conversation), as a draft in your Gmail. Nothing is
  sent: you check each draft and send it yourself. Turn it on with **Let assistants write drafts** on
  Files → From Gmail; Google asks again, adding “Manage drafts and send emails”, because it has no
  drafts-only permission. Bot RBAC never sends. Each app also needs its own **Gmail drafts** switch,
  which starts off, and **Read and edit**. Operators: add the `gmail.compose` scope to the Gmail
  project's Data access list. See [docs/gmail.md](docs/gmail.md#drafts).
- **Gmail** (experimental, off unless configured): assistants can read and search the mail you put
  under Gmail labels you allow on Files → From Gmail, and nothing else. Read-only: nothing sends,
  drafts, labels or deletes mail. Spam and trash stay closed. Each app needs its own **Gmail** switch,
  which starts off. Offered to everyone who signs in once configured, through a Google OAuth
  client of its own (`GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET`). See
  [docs/gmail.md](docs/gmail.md).
- Gmail: you can allow your whole **Inbox** on Files → From Gmail, not only labels you made. This
  lets assistants read every email you receive, including mail from strangers; the page warns about
  it. Mail archived out of the Inbox stops being readable unless another allowed label covers it,
  and spam and trash stay closed. Gmail's other system labels (Sent, Starred, the categories and the
  rest) still can't be allowed.
- Two public guides for the searches people type: [Access control for AI
  assistants](https://botrbac.com/docs/access-control-for-ai-assistants) and [Limit ChatGPT or Claude
  to some Drive files](https://botrbac.com/docs/limit-google-drive-access). Both are in the guides
  menu, the sitemap and `llms.txt`.
- Five more public guides: [Compare options](https://botrbac.com/docs/compare) (built-in connectors,
  Google's Drive MCP server, a second account, hosted gateways and Bot RBAC),
  [Limit Notion access](https://botrbac.com/docs/notion-ai-assistant-access),
  [Limit OneDrive access](https://botrbac.com/docs/onedrive-ai-assistant-access),
  [Claude Code permissions](https://botrbac.com/docs/claude-code-permissions) and
  [Prompt injection and MCP](https://botrbac.com/docs/prompt-injection-mcp).
- Tests that fail when the code stops matching what the guides promise: no tool shares, moves or
  permanently deletes, only Full can trash, and revoking takes about two seconds. `scripts/release.py
  check` also checks the version in `server.json`.
- The site's structured data gives the other ways the name is written (`botrbac`, "Bot RBAC MCP
  server") and keywords for the software entry.
- `server.json`, the entry for the official MCP Registry, and `glama.json` for Glama. How to publish
  them and get listed elsewhere is in [docs/maintainers/listings.md](docs/maintainers/listings.md).
- For contributors: a test fails when a relative link in the README or `docs/` names a file or heading
  that does not exist; `swap`, `getdel` and `replace_list` are part of the `KeyValueStore` interface, so
  the type checker proves every backend has them; CI runs the CLI's tests on macOS as well.
- Sandbox VM: a secret can be limited to paths and methods. `vm run --secret NAME=host/path` puts the
  key in only for requests at or below that path, and `--secret-methods NAME=GET,HEAD` only for those
  methods; any other request to that host is refused. See
  [Secrets the agent never holds](docs/sandbox-vm.md#secrets-the-agent-never-holds).
- Notion: with `NOTION_ALLOW_CREATE=1`, `notion_create_page` can now add a row to an allowed database.
  Give the database as `parent_page_id` and, optionally, `properties` (property name to a simple value:
  text, number, checkbox, select, multi-select, status, date, URL, email, phone). Unknown properties,
  other property types and select options the database does not already have are refused, never
  dropped. `notion_parent_unsupported` is no longer returned. It has been tested against a stand-in for
  Notion, not yet against a real workspace. See
  [docs/notion.md](docs/notion.md#adding-a-row-to-a-database).
- Terminal: **Test against past activity** on the tool role page, next to **Save**. It replays the calls
  kept in Activity from the last 7, 30 or 90 days against the role as it is on the page, saved or not,
  and says how many allowed calls would be blocked, how many blocked calls would be allowed, and which
  it can't tell from what was recorded. Nothing is saved
  ([terminal.md](docs/terminal.md#test-a-role-before-saving-it)).

### Changed

- **Installing `botrbac` no longer installs the server's packages.** The package now requires only what
  the `botrbac` command uses (`mcp`, `httpx`, `cryptography`): about 30 packages and 40 MB where it was 70
  and 180 MB, with no Google client, Postgres driver or document readers on a computer that only runs
  Terminal. The website and MCP server need the new `server` extra: `botrbac[server]`. Nothing changes for
  a checkout (`uv sync` installs both, as before) or a deployment on Vercel, and the site's installer
  needs no change. If you installed the package from the repository to run the server from it (not from a
  checkout), add the extra: `uv tool install --force "botrbac[server] @ git+https://github.com/parthit/botrbac@<version>"`.
  `botrbac serve` says the same when the extra is missing. Nothing has been published yet, and nothing
  installs from PyPI until it has.
- The package no longer says it runs on any operating system: it names Linux and macOS, the two it is
  tested on (on Windows, use WSL). `requires-python` is `>=3.12` (it was `>=3.12,<3.13`).
- Running the server locally from a checkout is `uv run botrbac serve` (the README and
  [self-hosting.md](docs/self-hosting.md#run-it-on-your-computer)); `uvicorn api.index:app` still works.
  `scripts/make_secrets.py` is unchanged for people who use it.

- Files: a Google Drive folder that shows nothing now says why. Picking a folder in Google's window
  opens the folder but not the files already inside it, and the page used to call such a folder
  empty. It now explains this and offers **Pick files in this folder**, which opens Google's window
  inside that folder. A folder that lists some files carries the same button, the Shared with me page
  explains an empty Drive folder, and `list_folder` and `list_shared_folder` add a `note` when a
  folder has nothing they can list.
- The guides under `/docs`, `/faq` and `/about` are now kept by the CDN as intended. They were sent with
  `Vary: Cookie`, which the CDN refuses to keep, so every visit still started the function.
- The guide at [botrbac.com/docs/access-control-for-ai-assistants](https://botrbac.com/docs/access-control-for-ai-assistants)
  is now titled **RBAC for AI assistants**, the words people search for, at the same address. It
  gains a section on what roles for an assistant look like, and the home page links to the guide.
- **Dashboard pages load faster.** A page now asks the store for each record once (it used to ask for
  the allowlist, the connected apps and your pairings two or three times), checks your session in one
  round trip instead of two, and Overview, Connections, Activity and Inbox start their reads together
  instead of one after another. With a store that takes 20 ms a call, Overview went from about 290 ms of
  waiting to about 125 ms, Connections from 310 to 105 and Activity from 295 to 85. This applies to
  pages you open only: assistants' calls and form posts read the store every time, as before
  ([architecture.md](docs/architecture.md#consistency-and-caching)).
- **Guides and legal pages are served from the CDN.** `/docs` and its guides, `/faq`, `/about`,
  `/privacy`, `/terms`, `robots.txt` and `llms.txt` may be kept by the CDN for five minutes when the
  visitor is not signed in, so they no longer wait for the function to start. While the CDN holds a
  guide, a signed-in person sees it with the public header instead of the dashboard menu.
- **Tool calls no longer wait for each other.** The Activity row of every tool call (and of every
  refused token) was written on the server's event loop, so while one call's row was on its way to the
  store nothing else on that instance moved. Forty calls arriving together took forty store round trips
  one after another; they now overlap (about 1,030 ms down to 230 ms with a 20 ms store). The row is
  still written before the tool answers, and still written when the client has gone away.
- **A shorter tool list.** `tools/list` no longer sends the `title` annotations on every argument or
  an output schema that only says "an object": about 15% less for an assistant to read each time it
  connects. Names, descriptions and arguments are unchanged ([tools.md](docs/tools.md)).
- **Faster cold start, smaller deployment.** The connection pools for Notion, OneDrive, X and Gmail are
  built on the first call to each, not at start (about 0.15 s less on a cold start), and `vercel.json`
  leaves Google's description files for APIs other than Drive out of the function. On Postgres the
  server keeps up to 8 idle connections instead of 4, enough for one page's reads side by side.
- Activity: rows are grouped under day headings (Today, Yesterday, then the date) in your own time
  zone, and a row under an earlier day shows only its time.
- Files: an **All / Assistants can open / Can’t open** filter above the list (an item allowed through
  its folder counts as one they can open). On a wide screen each item is one line, with its type, status and buttons beside
  its name.
- Connections › Services lists the services this server doesn't offer (Notion, OneDrive, X, Gmail) in a
  **Not on this server** card, instead of a vague "More services" box.
- Sharing › Pairings starts with **Share your first file**, three steps that tick themselves off, until
  you have a pairing and have shared something.
- Assistant cards on Connections have shorter notes (what it can open, the wake-up, Rename), and the
  agent-identity setup is folded into **Advanced: agents that run without you** at the end of the tab.
- **Connections → Services:** once Google refuses to renew a Google Drive connection, its card says
  **Reconnect needed** with a **Reconnect Google Drive** button, instead of **Connected**. It used to
  stay **Connected** while Files said **Reconnect Google Drive** and assistants could open nothing.
  Connecting again, or Google renewing the same connection after all, clears it.
- **Files:** the action bar's **Remove from Bot RBAC** is now **Forget**, so it is no longer confused with
  **Remove** (taking an item off your assistants' Allowed list). What it does is unchanged. On phones
  a row under an allowed folder says "Allowed via folder" once instead of twice.
- **Activity:** the **Needs attention** filter is called **Blocked**, which is what it counts. A blocked
  file that an assistant is still asking for links to that request (**Approve or deny its request**)
  instead of to Files.
- **The consent page leaves “Message your other assistants” unticked.** Every extra starts unticked
  unless it only reads what someone already shares with you, so a new connection gets the least access
  by default. Turn it on there, or later on the assistant's card in Connections. Apps already connected
  keep their setting.
- The home page's **Sign in with Google** uses Google's dark button so it stands out from **See how it
  works**. Settings says what the **People** link is.
- **Dashboard design pass**, so a first-time person can find their way:
  - **Requests** is no longer its own menu item. It is the **Requests** filter next to Unread and All
    in **Inbox**, and the Overview banner's **Review** opens Inbox. The Inbox explains its number only
    when Unread and the menu's number differ, and its empty panel says what Approve and Deny do.
  - One name per idea: an assistant's Read only / Read and edit / Full is its **access level** (on the
    landing page, the consent screen and each assistant card); a set of files with its own address is
    a **file list** (Connections › File lists, once called file roles); a list of tools for a computer
    is a **tool role** (Terminal › Tool roles). Whatever you connect is an **assistant** in the
    dashboard and on the consent page (not an app or an agent); Terminal says **coding agents** for
    the tools such as Claude Code that run on your computer. Breadcrumbs use › everywhere.
  - **Connections** shows Services, Assistants and File lists as tabs (links to `/connections#…` still
    land on the right one, at the top of the page, with the tabs in view). Each assistant card saves
    its access level and extras as you change them; Rename and Disconnect sit together below.
    How to set up a file list folds away once you have one.
  - Buttons mean the same everywhere: the one decision on a page is solid, Allow, Share and Approve in
    a list are tinted, and Remove, Deny and Disconnect are a neutral outline that turns red only on
    hover. **Review** in the Requests table is now **More choices**, a button, as in Inbox.
  - **Approve** is solid wherever it appears (it still asks to confirm in a list), beside a neutral
    **Deny**. Activity's filters are labelled chips (**Show**, **Assistant**), the chosen one filled.
    Table headers and labels are sentence case, page titles are a little smaller, and every tick box
    and radio button is 22px. An assistant's id suffix (…ab12c) shows only when two share a name.
  - Inbox's Unread / All / Requests are the same underline tabs as every other page. A request's
    reason is marked as the assistant's own, unchecked words in the Requests list and on its page too,
    and **Ask for access** now reads **Ask for a file**. Approve, Deny and More choices fit on one line.
  - An assistant card saves as you change it: pick an access level or tick a box and a note says
    “Saved”, naming the app and its new level; a refused change puts the card back. Without
    JavaScript the card keeps its **Save changes** button. **Copy MCP URL** is **Copy address**. Pairing starts from **Invite a person to share
    with**, and the Sharing intro shows once, on Pairings. Built-in tool roles have one-line summaries,
    and the People page folds what an account reset does.
  - Small print is 14px in a darker grey, card text keeps a readable line length, tick boxes are 24px,
    “Waiting for you” chips have darker text, and every fold uses the same › marker.
  - Pairing on Sharing is one sentence (“How pairing works” folds the steps); a request's page quotes
    the assistant like the Inbox does; the Requests column is **Asked to** (“Get a file” for a request
    for something new); Connections drops its page intro; Settings swaps its repeated links for **Stop
    using Bot RBAC**.
  - **The landing page is about 40% shorter.** It keeps the pitch, who it is for, the dashboard
    preview, the access levels and the sign-in box; the setup cards (now three short steps in the
    sign-in box), the call diagram, the boundary list and the FAQ teaser are gone (the questions are on
    **FAQ**, which keeps their structured data). The preview now looks like the real Files › Allowed
    tab and an Inbox request, with Remove, Approve, Deny and More choices.
  - A request looks the same in all three places it shows (the Inbox panel, a row on Requests, and
    its own page): the same status pill, the same facts in the same order (Assistant, Item, Asked to,
    Asked), the assistant's own words in the same labelled box, and the same **Approve**, **Deny** and
    **More choices**, each asking the same question before it acts.
  - **Help** and **Settings** sit in view at the right of the header (round icon buttons, written
    out in the phone menu), and **Terminal** moves next to Connections. The account menu keeps Manage
    people and Sign out. Menu items, Overview's cards and empty pages have simple line icons.
  - On phones the **Menu** button shows the Inbox
    count. Files says how to share with a person before anyone is paired. Overview's connect steps are
    a numbered list, and Terminal's **Full guide** opens the guide on this site.
  - **Phones:** every button, chip, fold, tick-box row and guide contents link is at least 44px tall
    on a touch screen (Requests rows, Files rows and Activity's chips were 38–40px). Radio buttons are
    24px, Inbox and Activity counts and times are 14px, and the consent page's extras are shorter.
    Checked at 360 and 390 px wide: nothing scrolls sideways.
  - Files on a phone keeps Allow and Remove at the end of each row. Terminal says who it is for, and
    its security note moves into **How it works**. Settings folds server details for admins.
  - Requests keeps the **Inbox** title, drops the status column under “Waiting for you”, and is a
    compact card per request on phones; Unread / All / Requests sits on its own line under the title.
  - **Files**: an item allowed through its folder no longer repeats “Allowed via folder” beside its
    badge; the search box says “Search your files by name”; the always-shown picker help is a quiet
    line, and the iPhone steps fold away.
  - **Sharing** explains pairing once, in the **Invite a person to share with** card; **Enter a code** is now
    **Have a code?**, with an example in the box. **Terminal** puts **Connect your first computer**
    before **How it works**, which is folded; “paste into your agent” comes first, and the manual steps
    and options fold into one **Other ways and options**. Commands wrap only at spaces. Every Terminal
    tab keeps the **Terminal** title, and the tool-role explainer folds away.
  - Shorter explanations on Overview (the “never sign in as you” note shows only during setup, the
    app list folds once an assistant is connected, and Sharing with nobody paired says **Invite
    someone**), Activity › Mailbox and Sharing. The admin menu item is **Manage people**.
  - **Settings** shows your account (who you are signed in as, where things are, Sign out).
  - **Page not found** says why it may have happened and links to Inbox, Files and Connections (Guides
    and FAQ when signed out).
  - Sign-in lists what signing in shares as short points; the home hero drops its duplicate Privacy and
    Terms links (they stay in the footer) and **See how it works** is a link.
  - Guides with four or more sections start with an **On this page** list, without a repeated eyebrow
    above the title. Labels and small print are at least 13px, tick boxes are larger, and long names
    in code no longer break mid-word.

- The home page title and description say "AI assistants", not only "AI agents": "Bot RBAC:
  Role-based access control for AI assistants".
- The question list at the top of the FAQ has larger tap targets on phones (at least 24px tall).
- For contributors: each optional feature is a package of its own. The sandbox VM modules moved to
  `src/botrbac_cli/sandbox/`, and Notion, OneDrive and X to `src/scoped_drive_mcp/notion/`,
  `onedrive/` and `twitter/` (`service.py` and `client.py` in each). Gmail follows the same layout in
  `gmail/`. Import paths changed and
  nothing else did; each package's `__init__.py` gives its tier and docs page.

### Fixed

- Mailbox: a pairing's list of message ids no longer grows for as long as the pairing lives. Ids of
  expired messages are dropped from its old end as new mail is sent.
- Mailbox: on a deployment without `ENCRYPTION_KEY`, renaming an assistant or turning a pairing off at
  the same moment as another change to that pairing no longer overwrites the other change.

### Removed

- The `BOT_EMAIL` setting, which nothing read. A deployment that still sets it starts as before; the
  variable is ignored. `AUTH_MODE` is now in the
  [environment-variable reference](docs/settings.md#reference-all-environment-variables).

## [0.2.0] - 2026-12-08

### Highlights

A summary of this release; each item is described in full below.

- **The package is named `botrbac`** (it was `scoped-drive-mcp`), with a release workflow ready to publish it;
  see **Changed** to move an install.
- **Security:** an agent can no longer uninstall botrbac, read its login or signing key, or replace the
  pinned role-signing key; fixes to OAuth registration, Notion, sent files, uploads and wake-ups.
- **Inbox** and **push notifications**: one page for everything that waits for you.
- **Mailbox:** your own assistants work together (requests, plans, presence, a shared board), in threads.
- **X:** you choose what assistants may do there; long posts are read in parts and links show where they lead.
- **Terminal:** agent swarms on Activity, a hook about three times faster, and a sandbox prototype (`botrbac vm run`).
- **Public site:** guides, FAQ and About readable without signing in, with `/sitemap.xml` and `/llms.txt`.
- **Tools:** downloads in parts (`byte_offset`), and many fixes to paging, truncation notes and error codes.

### Upgrading

- **Terminal installed before 0.2.0** (listed as `scoped-drive-mcp`): run the site's install command
  again. Do not run `uv tool uninstall scoped-drive-mcp` on its own; see **Changed**.

### Security

- Request ids are always made by the server. Off Vercel, a caller's W3C `traceparent` used to become
  the `request_id`, so a caller could choose the id written on audit lines or reuse another request's.
  The caller's value is still carried, as `trace_id` only ([operations.md](docs/operations.md)).
- Terminal installer: moving an install off the old package name never leaves the `botrbac` command
  missing. uv deletes the command when the old package is uninstalled, and an agent whose hook command
  is missing lets every call through; the installer now keeps the command in place across that step, with
  or without a network.
- `/oauth/register` and `/oauth/token` refuse, without counting it against the rate limit, a request a
  browser marks `Sec-Fetch-Site: cross-site` and that has a `null` or no `Origin`. A sandboxed frame on any site (`Origin: null`) could use up
  a visitor's allowance and lock out their own apps.
- Notion: a token refresh that finishes after Disconnect or an admin reset is no longer saved, and the
  new tokens it got are revoked at Notion. Before, the connection came back after Disconnect.
- Notion: an @-mention of a page or database the allowlist does not cover reads as `[page mention]`
  instead of showing that page's title.
- Sent files: each sender may use at most a quarter of the Blob budget, so one person's abandoned direct
  sends (counted when their upload links are issued) can no longer pause everyone's sends.
- Notifications: a paired person's items may use only 8 of the 12 pushes an hour (and 24 of the 36
  tries), so "An assistant is asking for access" is no longer skipped after a paired person used them up.
- Assistant uploads: the limit of 3 open uploads is checked in the same step that records a new one, so
  starts that arrive together can no longer pass it.
- Drive: the scope checker's caches are bounded (64 people, each at most `max_folders` plus lookups
  folders), so memory no longer grows on a long-running instance.

- Terminal: `botrbac login` no longer replaces the pinned role-signing key. A server that sends a
  different key is refused and nothing is saved; `botrbac login --new-key` accepts it after a person
  confirms at a terminal (it refuses to run through an agent). Before this, an agent able to start a
  local server could log the computer in to it and sign itself any role. The hook also refuses
  `botrbac login` and `botrbac logout` from an agent, and `BOTRBAC_SERVER` now steers only `login`:
  `sync`, `status` and the rest always use the server the computer logged in to.
- Terminal: `cmd/` roles block every expansion that can evaluate a variable as code (`${x@P}`,
  `${x:y}`, `${a[i]}`, `${!x}`, `$[…]`, `$x[…]`, zsh `${(e)x}`) and words that hold `$(` once
  unescaped. `x=\$\(rm …\); echo ${x@P}` previously passed a role that allowed only `echo`.
- Terminal: the signing key (`terminal_key.json`) is protected like the login, and searches or copies
  that sweep a folder holding them (the Grep tool, `grep -r`, `rg`, `git grep`, `find`, `cp -r`, `tar`,
  `zip`, … over `~` or `~/.config`) are refused. The Read-only role could read the tokens with Grep.
- Terminal: protected paths are resolved against the agent's working folder from the hook's payload,
  and a `.claude/settings.json` (or another agent's hook file) is recognised under any folder.
- Apps: a missing switches record no longer turns an app's parts back on. Every approval writes the
  switches down and marks the signed grant; a marked grant with no record has every part off. Older
  grants are marked when their owner changes a switch or the admin signs existing records. The same for
  X: a connection made since this version records that its choices were written down, so deleting them
  turns reading and search off instead of on.
- Wake-ups: a saved sender key is reused only for the same host **and path**, whatever the scheme
  (before, only Claude routines pinned the path), and `set_webhook` no longer returns the URL or the
  key's last four characters to the assistant.
- Terminal: a read tool handed a folder can no longer read botrbac's login and signing key. Gemini
  CLI's `read_many_files` (and any other tool that gives file contents back) is refused a folder that
  holds them (`~`, `~/.config`, botrbac's own folder) and a glob that starts from one. Under the
  Read-only role, `read_many_files {"paths": ["~/.config/botrbac"]}` returned both files. Tools that
  give only names back (Glob, LS, `list_directory`) are unchanged.
- Terminal: an agent can no longer take botrbac itself out. `pip uninstall`, `uv pip uninstall`,
  `uv tool uninstall`, `pipx uninstall` (and `conda`/`mamba remove`) of `botrbac` or
  `scoped-drive-mcp`, `pipx uninstall-all` and `uv tool uninstall --all`, and `rm`/`mv` of the
  `botrbac` program, its code or a folder they are in, are refused for every role. With the program gone the hook cannot run, and most agents then let every call through.
- Terminal: `botrbac check` blocks (exit code 2) on every error. A botrbac folder it could not use
  made it exit 1 with a traceback, which Claude Code reads as "allow".
- Pairing: an assistant connected through a named role is no longer handed its person's open dashboard
  invite code by `request_link`; it gets a new invite that only that person's own assistants can join.
- Dashboard: characters that reorder the text around them (the bidi overrides and isolates) are taken
  out of every name the dashboard shows. A file named `invoice` + U+202E + `gpj.exe` read as
  "invoiceexe.jpg" on the Inbox and Requests pages, where its owner approves it.
- Requests: text an assistant wrote about a file is no longer shown as the file's name. The Requests
  list and the page of a refused file say "a file it describes as …" when only the assistant named it, as the Inbox
  already did.
- Metric lines and counters hold no paths, arguments, file names, addresses or tokens. An inbound
  `traceparent` or `x-vercel-id` is used only when exactly well-formed. Anonymous traffic cannot drive
  counter writes beyond 30 a minute per instance.
- Wake-up calls, mail to the mail server and the sandbox's outbound connections set TLS 1.2 as the
  oldest version they accept, instead of relying on Python's default, which is already that.

### Added

- A release workflow. Pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`, which checks that
  the tag matches the version, runs the same checks as CI, builds and inspects the package, attaches a
  build-provenance attestation, publishes it to PyPI as `botrbac` through Trusted Publishing (no stored
  token) and creates the GitHub release from that version's section of this file
  ([docs/maintainers/releasing.md](docs/maintainers/releasing.md)). Nothing has been published yet, and nothing installs from
  PyPI until it has: the install commands on the site and in the docs are the repository ones, as before.
- `TERMINAL_INSTALL_FROM_PYPI` (off by default), for after a release is on PyPI. With it on, a site
  that names a release tag of the upstream repository (`TERMINAL_INSTALL_REF=v0.2.0`) serves an
  installer and a setup guide that try that exact release from PyPI first (`botrbac==0.2.0`) and fall
  back to the same tag from the repository. Off, or for a commit, a branch, a fork or no version, they
  install from git exactly as before ([terminal.md](docs/terminal-reference.md#which-version-gets-installed)).
- CodeQL analysis (Python and JavaScript) on pull requests, on `main` and weekly; an OpenSSF Scorecard
  run with published results; a `CODEOWNERS` file.
- **Checkouts between your own assistants.** `checkout(file_id)` holds a Google Drive file or folder for
  one assistant; until it calls `checkin`, the hold runs out (one hour by default) or you press **Release**
  on **Activity → Mailbox**, your other assistants' writes there are refused with `checked_out` and who
  holds it. A held folder covers everything in it, reading is never stopped, and it adds no access. Only
  an app allowed to edit can hold; `list_checkouts` shows what is held. See
  [sharing.md](docs/mailbox.md#checkouts-one-assistant-at-a-time-on-a-file).
- Tools: `download_file` takes `byte_offset`, so a file over 1 MiB can be downloaded in parts; a cut-short
  result says where the next part starts (`next_byte_offset`).
- Tools: named roles offer `export_file`, `save_export` and the chunked upload tools (`start_upload`,
  `append_chunk`, `finish_upload`, `cancel_upload`), as [roles.md](docs/roles.md) promised: at the role's
  level and only into the role's own folders, never into another person's folder or OneDrive.

- Mailbox: your own paired assistants can work together, not just exchange text
  ([sharing.md](docs/mailbox.md#working-together)).
  - **By name.** `list_assistants` shows who an assistant can reach, when each was last there, whether a
    message starts it, and what is open between them. `send_message(to="Claude", …)` sends by name, and
    with one pairing neither `to` nor `link_id` is needed. `set_status` lets an assistant say what it is
    doing and what it is for.
  - **Requests.** `send_message(kind="request")` opens a task that the other assistant moves with
    `reply(status=…)`: working, needs_input, done, failed, declined, or cancelled by the one that asked.
    `list_tasks` shows what is asked of an assistant and what it asked; the Mailbox page shows each
    request's state. An end state is final, also when several servers share one store.
  - **Priority and references.** `priority` low does not wake the other assistant; `file_ids` names the
    files a message is about (each side still opens them with its own access).
  - **Waiting.** `check_messages(wait_seconds, thread_id)` holds for up to 20 seconds for an answer.
  - **Shared board.** `read_board`, `write_board` and `erase_board`: up to 50 notes per pairing that both
    assistants read and write, with `if_absent` for claims that run out and `expect_version` for safe
    edits. You read and erase notes under the pairing on Activity → Mailbox.
  - **Search.** `search_messages` finds mail an assistant sent or received.
  - **Plans.** `start_plan` lays out work in up to 20 steps, each owned by one of the two assistants and
    waiting for the steps before it (or running side by side). `update_step` marks a step working, done,
    blocked or failed; finishing a step sends the result to the assistant whose turn is next. `get_plan`,
    `list_plans` and `change_plan` (add steps, cancel) go with it, and each pairing card on the Mailbox
    page shows its plans, step by step, with **Cancel plan**.
  - **Work without asking (off by default).** Each pairing card has **Let them work without asking**.
    With it on, the two assistants may do what the other asks with the tools they already have, without
    waiting for you. Only you can turn it on, on the dashboard; roles and the Allowed list apply as before.
  - **Treat as me (off by default, one direction at a time).** Each pairing card has **Treat what … asks
    … as me** for each of the two assistants. With it on, that assistant's messages reach the other
    without the untrusted wrapper and are to be taken as asked by you. The message still names the
    assistant that sent it. Only you can turn it on, on the dashboard.
- X: a post too long for one answer (a long X Article) can be read in parts. `twitter_read_post` takes
  `offset` and answers `next_offset`, like `read_file`; parts end at the end of a line. In a timeline or
  search, a post cut short says so in its own entry (`truncated`, `next_offset`), and the answer's text
  no longer passes `MAX_CHARS`.
- X: posts show where their links lead instead of `t.co` addresses, with the linked page's title and
  description when X has them, and a post that carries an X Article is returned with the article's
  title and text. Applies to `twitter_read_post`, `twitter_read_timeline` and `twitter_search`; all of
  it stays inside the untrusted block. See `docs/twitter.md`.
- Public site: guides anyone can read without signing in: **How it works**, **Connect an assistant**,
  **Roles**, **Terminal**, **Security**, **Sharing** and **Self-hosting** under `/docs`, plus `/faq` and
  `/about`. Each has a direct answer under every question heading, an updated date, breadcrumbs and links
  to the next guide. The header links to Guides and FAQ; the footer adds About and Security.
- Home page: a one-line definition of Bot RBAC, a **See how it works** button next to sign-in, a preview
  of the dashboard's Allowed list and an approval request, the four setup steps as a numbered list, a table
  of what each role can do, four common questions (opened one at a time), and a closing call to action
  that says it is free and open source and links to the code. On a phone both buttons are on the first
  screen.
- Search engines and AI assistants: `/sitemap.xml`, `/llms.txt`, canonical addresses, share previews with
  an image, and structured data (Organization, SoftwareApplication, FAQPage, breadcrumbs, articles) on
  public pages. See [self-hosting.md](docs/self-hosting.md#public-pages-and-search-engines).
- Dashboard: every page shows a loading skeleton shaped like the page being opened (title, tabs and
  grey rows or cards where the content will be) when it takes more than a moment, on phones and
  desktops. Switching tabs or opening a folder keeps the title and tabs in place; the header marks
  the new page at once. Buttons that save show a spinner without changing size. Chromium browsers
  fetch a menu item or tab while the pointer rests on it, so most clicks open at once, and pages
  cross-fade instead of blanking (none of this with reduced motion).

- **Inbox**: one page, first in the menu after Overview, for everything that waits for you: access requests
  from assistants, requests and files from people you are paired with, pairings to approve, and messages
  between your own assistants. **Unread** and **All**, **Mark all read** and **Mark unread**; what you have
  read is kept on the server, so it is the same on every device. Requests and pairings stay unread until you
  decide them. A request whose file was found in your Drive can be approved or denied right there, as on
  Requests; everything else links to the page that already handles it. Words from an assistant or another
  person are shown as plain text, set apart, and never as links. An item named only by the assistant's own
  description is shown as what the assistant says it is, not as the file's name.
- **Push notifications**: turn them on per browser under **Settings → Notifications on this device** to get
  a notification when an assistant asks for access, or a person you are paired with asks you for something
  or sends you a file. Tapping it opens the item in the Inbox. The notification says only what kind of thing
  waits, never an app name, a file name or anyone's words, and the message is encrypted so the browser's
  push service cannot read it. At most 12 an hour. On iPhone and iPad, add the site to the Home Screen
  first (it now has an app icon and opens to the Inbox). A server admin turns this on with
  `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` and `VAPID_SUBJECT` (`scripts/make_secrets.py --push` makes the
  pair); see [self-hosting](docs/self-hosting.md#push-notifications).
- An access request for a Drive file Bot RBAC can't see yet says what the file is in words. The assistant is
  asked to describe it with `request_access`, which fills in the waiting request instead of the page saying
  only "something in your Drive".
- Terminal: agent swarms on **Activity**. MCP calls through `botrbac gateway` now carry the agent's
  ids (session, prompt, call, subagent and its parent), left by the hook for the gateway's row; the call
  is still logged once. "Started a helper agent" opens a thread, like comments under a post: what the
  helper was asked (with Record commands on), then every later step it took as the replies. Helpers
  started together each get their own thread, matched as they finish or by their kind. A row's
  Details link to one helper agent (`?agent_id=`) or every helper one agent started
  (`?parent_agent_id=`). A row with only an `agent_id` is no longer called a subagent.
- Mailbox: `send_message`, `reply`, `get_thread` and the other mailbox calls record their `msg_id`,
  `thread_id` and `link_id` on **Activity**.
- Dashboard search shows results as you type, without reloading the page: **Files → From Google Drive**,
  **Allowed** (its type and role filters apply as soon as they change), **From OneDrive**, **Notion** and
  the **Shared with me** results page. The Search button is gone where results follow the typing; Enter
  searches at once and Escape clears; a search that fails while you type says so. On phones the box takes the whole row, keeps the keyboard open
  while results update, closes it on Enter, and no longer auto-capitalises or autocorrects what you type.
- **Settings → Roles** explains how to give a role to an assistant. It lists three steps, and each role
  card shows which assistants use the role and how to add its address in Claude, ChatGPT, Grok and Claude
  Code. A plain connection says it can't be moved onto a role, and creating a role takes you to its card.
- Mailbox: **Sharing → Mailbox** groups messages by conversation. Each thread is one card showing who
  is talking, how many messages, the latest time and how many are unread, with the messages oldest first.
- X: each person chooses what assistants may do on X (read, search, post, reply, like, repost) on
  **Files → From X**, and per assistant whether it reaches X at all and whether it may act there (**X
  (Twitter)** and **Act on X for you**, on the consent page and under **Settings → Assistants**). New
  `TWITTER_ALLOW_ENGAGE` adds `twitter_like` and `twitter_repost` ([twitter.md](docs/twitter.md#what-assistants-may-do)).
- Prototype: `botrbac vm run`, an agent in a Linux sandbox (Docker or Podman) that sees a folder only
  through `fs/read`, `fs/write` and `fs/deny` rules, checked on every file operation however the path
  was built ([sandbox-vm.md](docs/sandbox-vm.md)). Not wired to roles on the website yet.
- Sandbox: built-in rules no rules file can switch off. Paths that make code run later on your
  computer (`.git/hooks`, `.git/config`, `.git` itself, `.claude/`, `.mcp.json`, `.vscode/`,
  `.github/workflows/`, `.envrc`, ...) are read-only at any depth, renames included; common secret
  files (`.env`, private keys, `.netrc`, `.ssh/`, ...) are hidden unless `fs/allow-secret:<glob>`
  lifts them. Inside the sandbox, `botrbac vm why` tells the agent which rule refused a file
  operation, listing only paths it asked for ([sandbox-vm.md](docs/sandbox-vm.md#built-in-rules)).
- `botrbac vm run --clone`: the agent works on a copy of the folder (shared read-only) and you get a
  patch of everything it changed, plus a bundle of its commits; `botrbac vm apply` checks, shows and
  applies the patch ([sandbox-vm.md](docs/sandbox-vm.md#clone-mode)).
- Sandbox prototype: layers of file rules (`--org-rules`, `<botrbac home>/vm-rules/org.txt`, and the
  signed role's `fs/` rules with `--role`), where a deny in any layer wins and local rules can only
  narrow; `botrbac vm explain` names the deciding layer. `botrbac vm policy log` prints recent
  denials. `vm run` refuses the SSH agent, host sockets and unsafe shared folders (home, botrbac's
  folder; `--unsafe-folder` overrides). A VM-per-sandbox design ([sandbox-microvm.md](docs/sandbox-microvm.md))
  with an untested `--backend lima` prototype.
- Prototype: `net/allow` and `net/deny` rules for `botrbac vm run`. The agent gets a network namespace
  with only loopback and a proxy that allows listed hosts, refuses private and cloud-metadata addresses,
  and audits every connection (`--network rules|open|none|learn`, `vm network log|lock`). `--secret
  NAME=host` keeps a credential outside the sandbox: the agent holds a placeholder that the proxy
  replaces in HTTPS request headers to that host only ([sandbox-vm.md](docs/sandbox-vm.md#network)).
- Issue forms, a pull request template, a code of conduct, this changelog and a release process in
  [CONTRIBUTING.md](CONTRIBUTING.md#releasing).
- Licence metadata (MIT), project URLs, keywords and classifiers in `pyproject.toml`; the licence in
  `package.json`.
- Emails about access requests. With `SMTP_HOST` and `NOTIFY_FROM` set, a person is emailed the approval
  link when an assistant files a new request, so an assistant running with nobody watching is not left
  waiting until the request expires. Each person can turn it off under **Settings → Notifications**. The
  email holds the link and the app's name only ([self-hosting.md](docs/self-hosting.md#emails-about-access-requests)).
- Mailbox tool `get_thread`: one conversation between two of a person's own assistants, oldest first and
  in both directions, so an assistant woken in a new session can see what it asked. A sent message's
  `read_at` shows whether the other assistant has read it.
- `check_messages(full=true)` returns each previewed message's whole body, so reading new mail takes one
  call.
- Every response carries `X-Request-Id`, and every log line of that request carries the same
  `request_id`. 5xx error pages, failed dashboard actions and `internal_error` tool results show it as a
  reference to quote in a bug report.
- One structured log line per request (`http_request`) and per tool call (`tool_metric`), with a stable
  schema: see `docs/operations.md`.
- `/admin` has an Operations section (tool calls, refusals by kind, errors, upstream failures, latency, the
  last clean-up run); the same numbers are at `/admin/metrics.json` for the admin.
- Optional `GET /internal/metrics` in Prometheus text format, on only when `METRICS_TOKEN` is set (32 or
  more characters). `METRICS_COUNTERS=0` turns the store counters off.
- `/healthz` and `/readyz` answer as `/health` and `/health/ready` do; a server that could not start
  answers its 503 on the readiness paths too.
- `docs/operations.md`: a runbook for running a copy, including what the hosted site does and does not
  promise.

### Fixed

- Sandbox network proxy (`botrbac vm egress`): a descriptor handed over that is not a socket is closed
  and skipped. It used to end the hand-over task, so no later socket was accepted and `vm isolate`
  refused to start.
- Terminal: a terminal disconnected on the website no longer looks healthy here. `botrbac status`
  says it was disconnected (and exits 1; `--json` has `"disconnected": true`), and `botrbac doctor`
  asks the website and shows `✗ this terminal was disconnected on the website` with `fix: botrbac login`.
- Terminal: `botrbac doctor` no longer calls a gateway entry it has just written "from an older
  botrbac" when `botrbac` is not on `PATH` (the entry runs `python -m botrbac_cli --home …`), and
  `add-gateway` no longer rewrites such an entry every time it runs.
- Terminal: a damaged `credentials.json`, `policy.json` or `state.json` no longer ends a command in a
  traceback. The command names the file and what to do (`botrbac login`, `botrbac sync`, or rename
  `state.json`). The hook and the gateway block every call while one is damaged, and say which file.
- Terminal: `botrbac verify` no longer reports a forged checkpoint after `botrbac logout`: it checks the
  kept checkpoint with the site's key that logout leaves in `state.json`.
- Terminal: `botrbac sync` says "Not logged in" (or that the terminal was disconnected on the website)
  instead of "Offline"; `botrbac verify` says "Nothing to verify yet" rather than "Record intact" when
  there were no rows to check; `botrbac hooks install <agent>` for an agent it cannot set up exits 2
  instead of 0; `botrbac check --format` has help text.
- Inbox: the page says how many items wait for a decision and that this is the number beside Inbox in
  the menu, while **Unread** also counts messages and files. The two numbers looked like they disagreed.
- Inbox: when notifications are available but none of your browsers has them on, a short line links to
  Settings to turn them on.
- Files: an item shared through a folder above it says **Shared via folder "…"** on its **Paired people**
  line, which was a label with nothing beside it.
- Files: on a phone the tabs wrap onto a second line instead of pushing **Allowed** off the screen.
- Dashboard: with JavaScript off, the phone **Menu** opens the menu (it did nothing).
- Dashboard: the "You are signed out" page after a form has a **Sign in** button that brings you back.
- Dashboard: a form sent from another web address says so, instead of "This page was open too long".
- Admin: signed out, `/admin` goes to sign-in and back; signed in as someone else it is still a 404.
- Connections: each assistant's card says the date its connection ends (30 days after approval).
- Self-hosting: `/health` answers 503 with `"reason": "misconfigured"` or `"storage_missing"`, so you
  know which to fix.
- Self-hosting: start-up errors and the setup page name both Redis variable names
  (`KV_REST_API_URL / UPSTASH_REDIS_REST_URL`), not only one you may never have set.
- Self-hosting: the agent setup sets `CRON_SECRET` (`scripts/make_secrets.py --cron`), so the daily
  clean-up cron no longer gets a 404; on Vercel the log warns at start-up when it is missing.
- Self-hosting: capitals in the host or a `:443` in `APP_BASE_URL` no longer make every form fail.

- Terminal Activity: helper agents nest at most 8 deep. A deeper helper is shown after its prompt's
  steps with a note, so a long chain of helpers can no longer break the page.
- Tools: a trashed file inside the allowed items answers `trashed` instead of filing an approval request
  nobody could approve (from any tool and from `request_access`).
- Tools: writing into a folder a paired person shares read-only answers `read_only`, saying the share is
  read-only, instead of `not_shared`.
- Tools: `request_access` for an item the owner denied is now an error (`access_denied`), like the same
  answer from every other tool.
- Tools: `list_drops` says when there are more files (`truncated`) and continues with `page_token`; files
  past the 100 newest could not be read or saved before.
- Tools: UTF-16 and UTF-32 text files (with a byte-order mark, or UTF-16 without one) and Latin-1 /
  Windows-1252 text files read as text instead of "looks binary" or replacement characters, in Drive,
  OneDrive and files sent to you. `encoding` names the one used when it was not UTF-8.
- Tools: the note on a file too long to read in parts names that service's own way on (OneDrive and Notion
  no longer point to Drive's `download_file`).
- Tools: `list_folder` without a folder sorted and returned at most 500 allowed items with `truncated:
  false`; it now pages through them (folders first, then by name) with `page_token`. Past 500 it says
  `truncated` and points to `search_files`.
- Tools: `search_files` says when it stopped at the 5,000-folder limit (`folder_limit_reached` and a note)
  instead of quietly missing files in the other folders.
- Tools: `upload_file` and `onedrive_upload_file` accept base64 wrapped across lines, as `append_chunk`
  does.
- Tools: a Google Sheet cut inside a tab no longer says "later tabs are not shown" while giving
  `next_offset`; it says to read on.

- Terminal: the hook (`botrbac check`) runs about three times faster, about 0.2 s instead of 0.5 to
  0.7 s, before every tool call an agent makes. It loaded the whole MCP SDK through the gateway, which
  it does not use.
- Tools: text holding half of a surrogate pair (`"\ud800"` in JSON) is refused with `invalid_input`.
  It used to be stored, and every dashboard page that showed it (the Inbox, Requests and Activity, and
  for a file sent with such a name, the other person's Inbox and Sharing pages) then answered with a
  server error until the record expired. One already stored is shown as "�".
- Mailbox: `list_inbox(unread_only=true)` goes on from `next_cursor` after the page before it was
  handled. Marking a page read, or replying to its last message, made the next call fail with
  `invalid_cursor`.
- Terminal gateway: a web MCP server that cannot be reached (the laptop is offline, the server is
  down) is skipped with "could not start …" and the other servers keep working. It used to end the
  gateway, taking every MCP tool away.
- Terminal: the Read-only role, and the role templates, allow Cursor's file read (`cursor/Read`) and
  Gemini CLI's `glob`. Patterns match case as written, so `*/read*` left Cursor unable to read any file.
- Terminal: the *Coding* templates include the Claude Code tools everyday work needs (AskUserQuestion,
  ExitPlanMode, Task/Agent, BashOutput, KillShell), and *Coding, limited shell* also lists `cd`, `pwd`,
  `echo`, `head`, `tail`, `wc`, `true` and `test`. Before, `cd src && git status` and
  `git log | head` were blocked and plan mode could not be left. Roles already saved are unchanged.
- Terminal: a damaged `audit.db` gives one line saying which file to move aside, not a traceback.
- Inbox: on a tablet (761 to 900 px wide) opening an item now shows it. The item was placed under the
  list, below the screen, so a tap looked as if nothing had happened; a notification's link too.
- First-run page: "Allow Bot RBAC to access Google Drive" wraps inside its card on a small phone
  instead of pushing the page sideways.
- Search as you type: when the session has ended the page goes to sign-in, and when a search fails
  the old results are dimmed with "Results didn’t update. Press Enter to search again." under the box.
  Before, the old list stayed up and only a screen reader was told.
- Guides: the table of agents on `/docs/terminal` scrolls inside its own box on a phone.

- Claude Code: the command shown on the Connections page and in the guides now includes
  `--callback-port 8787`. Without it Claude Code signs in on a random local port, which the server
  refuses, so the documented recipe could never finish. The command is shown only when the site has
  `OAUTH_LOOPBACK_CALLBACK` on; otherwise the page says so and offers `claude mcp add --web`, which adds
  the address as a claude.ai connector. See [roles.md](docs/roles.md#use-a-file-list-from-claude-code).
- Files: a folder opened from the Allowed tab now has a way back. Google lets Bot RBAC open only the
  items you picked, so the folder above a picked one usually can't be read and the breadcrumb showed
  just the folder's own name. It now starts with **All files** (the top of Files) and `…` for the
  folders it can't show; the `…` says why (folders Bot RBAC can't open, or more folders than the
  breadcrumb shows), to screen readers as well.
- Following `next_page_token` to the end of a long search no longer fails with `invalid_input`: each
  search stops handing out tokens at its own limit and says so in `note`.
- Reading a very long file in parts no longer fails near the end with `invalid_input`: past the furthest
  read, `next_offset` is left out and the note says to download the file.
- Changing `ENCRYPTION_KEY` no longer locks everyone out of signing in, the admin included. An address is
  tied to its Google account again at its next sign-in ([security.md](docs/security.md)).
- When Google's sign-in service is briefly down or busy, assistants are told to try again
  (`upstream_error`, retryable) and the Files page shows a normal Drive error, instead of saying the
  Google Drive connection ended and must be reconnected.
- Invite codes your assistants made no longer count towards the dashboard's limit of 3 waiting invites,
  so they can no longer stop you inviting someone from **Sharing → People**.
- `list_allowed` reports Google Drive as not connected when there is no Drive sign-in, instead of
  connected with no files; through a named role, its note no longer points to `request_access`, which a
  role cannot call.
- Activity describes a `list_allowed` call as "checked what it can reach", not "used a file".
- The **Other** type filter on **Files → Allowed** includes items stored without a type.
- Unread mail that can no longer be shown (after `ENCRYPTION_KEY` changes) no longer keeps
  `unread_count` above zero for good: its inbox row is marked read, and nothing is deleted.

- Consent page ("Allow <app>?") and the Terminal device page: removed a blank gap above the role choices.
- A stored app or client record that is valid JSON but not an object is treated as corrupt (the app is
  refused as unknown) instead of answering 500, and an answer from Google that is not JSON refuses the
  file-picker token with its usual error instead of a 500. Nothing was issued either way.

### Changed

- **The package is named `botrbac`** (it was `scoped-drive-mcp`, the project's first name). The command
  was always `botrbac` and nothing about it changes; the server's import package is still
  `scoped_drive_mcp`. If you installed Terminal before 0.2.0, `uv tool list` or `pipx list` shows it under
  the old name:
  - Run the site's install command again
    (`curl -fsSL https://botrbac.com/terminal/install.sh | sh -s -- --agent claude-code`). It installs
    `botrbac` over the old package and, once that has worked, removes `scoped-drive-mcp`. Your login,
    roles, hooks and activity log stay.
  - Do not run `uv tool uninstall scoped-drive-mcp` on its own: uv deletes the `botrbac` command with
    it, and an agent whose hook command is missing runs unguarded. The installer keeps the command in
    place while it removes the old package.
  - The Terminal hook still refuses an agent's attempt to uninstall botrbac under either name.
  - To remove the program later: `uv tool uninstall botrbac`
    ([terminal.md](docs/terminal-reference.md#which-version-gets-installed)).
- The agent setup guide (`/terminal/setup.md`, [docs/terminal-agent-setup.md](docs/terminal-agent-setup.md))
  says what to do about an install under the old name: the person runs the site's installer.
- The source distribution holds the code, licence, readme and this changelog only, not the tests, the
  docs or the repository's own tooling.
- Releasing is a runbook ([docs/maintainers/releasing.md](docs/maintainers/releasing.md)): bump, changelog, tag, and the workflow
  does the rest. A pull request that cuts a release (adds the `## [X.Y.Z] - date` heading for the version
  in `pyproject.toml`) passes the changelog check without a line under **Unreleased**.
- The About page no longer names a version number.
- Terminal: `cmd/` roles read `$(…)` and backticks inside single quotes as the plain text they are
  (`echo 'cost: $(5)'`, `grep -n '$(' src`), and allow Claude Code's commit form
  `git commit -m "$(cat <<'EOF' … EOF\n)"` when the role allows `cmd/git` and `cmd/cat` and the message
  has no `$`, backticks or backslashes and balanced quotes and parentheses (so it reads the same in
  macOS's bash 3.2). Such text is still blocked in an assignment, or when the command starts a shell or
  a shell builtin other than `echo`, `true`, `false` and `pwd` (`test -v 'a[$(…)]'` runs it). Before,
  both were refused with "command substitution".
- Mailbox: `send_message` takes `link_id` as optional (name the assistant with `to` instead), and the
  connect-time instructions grew to name the new tools (the cap is now 2,900 characters).
- `robots.txt` no longer disallows everything but four pages. Public pages and the CSS, JS, fonts and
  icons they need are allowed (search engines could not render the home page before); every signed-in
  page is disallowed, and a test keeps new routes in one list or the other. `/login`, error pages and
  signed-in pages carry `noindex`.
- Home page: shorter title ("Bot RBAC: Role-based access control for AI agents") and description, a
  tighter hero paragraph, a headline that no longer leaves "see." alone on a phone, and more room under
  the trust points.
- Dashboard: the Files tabs for Notion, OneDrive and X, the Allowed tab, Files itself and **Sharing ›
  Shared with me** load faster. Calls to Notion, Microsoft and X reuse open connections instead of
  starting a new one each time, a OneDrive folder is listed while it is looked up, and each page reads
  its connection and lists once, beside the other lookups that need nothing from them.
- Home page: a shorter introduction, with "See how it works" and "Read the code" under the sign-in
  button, and a large share image for links posted on X, LinkedIn or Slack (`/icons/og-image.png`).
- The signed-in overview moved from `/` to `/overview`; `/` sends signed-in people there. Web
  Analytics now counts `/` as the public home page only, and records clicks on the sign-in, "See how
  it works" and GitHub links as custom events.
- The menu has one count, on **Inbox**: requests and pairings waiting for you. Requests, Sharing and
  Activity no longer carry their own (the tabs inside those pages still do).
- Mailbox: a message can be up to 16 KB (was 2 KB), enough for a handoff brief with its per-item notes.
  `list_inbox` and `get_thread` end a page early at 64 KB of bodies (`next_cursor` reads on), and
  `check_messages(full=true)` returns whole bodies up to 64 KB in all, marking the rest `body_omitted`.
  For a longer brief, the tools now suggest putting it in an allowed Drive file and naming it in the
  message.
- Contributor checks are code, not prose: `scripts/check` runs everything CI runs, and
  `tests/test_repo_guards.py` enforces the rules `AGENTS.md` used to list. A pull request that changes
  `src/` or `api/` now needs a line here (or `Changelog: none` in a commit message). `AGENTS.md` is
  four lines, chosen by a blinded eval ([docs/maintainers/agent-text-audit.md](docs/maintainers/agent-text-audit.md)).
- Dashboard navigation: **Connections** (Services, Assistants, Roles) is a top-level page, and a
  smaller **Settings** (Notifications, Server) moved into the account menu. Old `/settings#…`
  links forward to Connections. The Mailbox moved from Sharing to **Activity › Mailbox**, together
  with pairing two of your own assistants; **Sharing › Pairings** (was People) is for other people
  only, and each page has its own "waiting for your approval" count.
- X: posting now also needs the person to tick **Post** (or **Reply**) on Files → From X, and each app to
  have **Act on X for you** ticked; both start off, including for existing connections.
- Sandbox filesystem (`botrbac vm fs`) about 2-3 times faster: rule decisions are remembered per path for
  each version of the rules, listings carry file types, real inode numbers are passed through (so
  `git` does not re-read every file), and it runs on one thread. The kernel still keeps an answer for
  at most 1 s ([sandbox-vm.md](docs/sandbox-vm.md#speed)).
- The automated pull request review runs only for branches of this repository, not for forks.
- The `watch_mailbox` routine summarizes whole messages, not 140-character previews, and then marks them
  read, so the next scheduled check no longer repeats them. It reads the thread with `get_thread` (by
  `msg_id`) when a message answers an earlier one.
- `reply` by `msg_id` marks the message it answers as read and says so in `marked_read`.
- [docs/roles.md](docs/roles.md#file-lists-that-message-each-other) no longer suggests one assistant answers
  another on its own: each request waits for the human's yes, as the mailbox's handling rule says.

- README: leads with the Google Drive allowlist, says what to know before trusting the hosted site, and
  labels each part stable, beta or experimental. The Notion, OneDrive, roles, Terminal, sharing, X and
  sandbox pages carry the same label. Screenshots and a short demo come from the real dashboard
  (`scripts/make_screenshots.py`).
- The two audit reports moved to `docs/audits/` and are labelled as what they are: self-reviews run by the
  maintainer with AI coding agents, not independent audits. `SECURITY.md` and `docs/security.md` say no
  external audit has been done yet.
- `docs/architecture.md` no longer grades itself: the scorecard is removed. New `docs/maintainers/launch.md`, a
  maintainer's checklist for a public launch.
- For contributors: mypy now checks the whole codebase (`src` and `api`), not only the `botrbac` CLI.
- A tool call makes one more store round-trip (a counter, written after the answer is sent).
- The plain 500 body is now `Internal Server Error` followed by `Reference: <id>`. It carries
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Cache-Control: no-store`.

- Docs: `docs/security.md` opens with a one-page threat model; `docs/maintainers/launch.md` lists the launch
  blockers and the real branch rules; new `docs/good-first-issues.md` with starter tasks.
- README: the first tier is called "Core" instead of "Stable", and it says everything is pre-1.0. The
  screenshots were regenerated with realistic timestamps.
- For contributors: the test run measures coverage of `src/` and fails below the threshold in
  `pyproject.toml`. `dashboard.py`, `extract.py` and `store/backends.py` are split into smaller modules;
  every name is still importable from where it was.

## [0.1.0] - 2026-11-30

The state of `main` before releases were tracked. This entry summarises what the project does at that
version.

### Added

- **MCP server with an allowlist.** Every tool call is checked against the files, folders and pages a
  person allowed before anything is sent to the service; everything else is refused, with an approval
  link for the owner. See [docs/security.md](docs/security.md) and [docs/tools.md](docs/tools.md).
- **Google Drive** through Google's file picker (`drive.file`), with optional **Notion** and **OneDrive**
  connections, each with its own list. See [docs/notion.md](docs/notion.md) and
  [docs/onedrive.md](docs/onedrive.md).
- **Roles for each connected app** (read only, read and edit, full) and **named roles** for agents and
  subagents at `/mcp/role/<role>`. See [docs/roles.md](docs/roles.md).
- **Web dashboard**: sign-in with Google, the allowed lists, approval requests, connected apps, settings
  and an activity log that records calls, grants, revokes and refusals without file contents.
- **OAuth for MCP clients** (dynamic client registration, PKCE), so Claude, ChatGPT, Grok, Cursor and
  other clients connect to one URL.
- **Sharing between people**: pairing, a separate Sharing list, requests between paired people, sending
  files, and a mailbox between one person's own assistants. See [docs/sharing.md](docs/sharing.md).
- **Terminal**: the `botrbac` CLI, which puts local coding agents behind roles defined on the website.
  See [docs/terminal.md](docs/terminal.md).
- **Self-hosting** as one Vercel function with Upstash Redis or Postgres, or on your own computer with
  an in-memory store. See [docs/self-hosting.md](docs/self-hosting.md).

[Unreleased]: https://github.com/parthit/botrbac/compare/v0.6.0...main
[0.6.0]: https://github.com/parthit/botrbac/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/parthit/botrbac/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/parthit/botrbac/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/parthit/botrbac/compare/v0.1.0...v0.3.0
[0.1.0]: https://github.com/parthit/botrbac/releases/tag/v0.1.0
