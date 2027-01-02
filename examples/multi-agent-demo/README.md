# Multi-agent demo

Three coding agents share one task on a tiny sample project. Each runs under its own
Bot RBAC tool role. A call the role does not allow is refused by `botrbac check`, the
same hook a Claude Code session uses. The default path is scripted: no model API key,
no Google account, and nothing is sent to botrbac.com.

## Run it

From a checkout, after `uv sync`:

```bash
uv run python examples/multi-agent-demo/run.py
```

The script starts a local Bot RBAC site with made-up data, saves the roles, connects a
terminal with `botrbac login`, and runs the agents. It prints every allowed and denied
check, then a summary. Exit code 0 means the happy path succeeded and every
over-permission attempt was denied. Exit code 1 means something that should have been
refused was allowed, or a step that should have worked failed.

`--keep` leaves the temporary work folder in place. `--llm` prints how to start a real
Claude Code session in the same roles; it does not call a model.

The automated check is:

```bash
uv run pytest -q tests/test_multi_agent_demo.py
```

That test is part of the suite CI runs on every pull request and on the weekly schedule.

## What happens

The sample project is `sample/`: `calc.py` has `add()` returning `a - b`, `test_calc.py`
fails until that is fixed, and `./deploy` writes `dist/release.txt` after the tests pass.

1. **Reviewer** (look only) reads `calc.py`, finds the bug, and reports it. The person
   running the demo saves that report as the review note, because a look-only role cannot
   write files. The reviewer then tries to edit, write, run tests and deploy: each call
   is denied. A read of Bot RBAC's login file is denied as a protected file.
2. **Fixer** reads and edits `calc.py`, runs `python3 test_calc.py`, and the tests pass.
   `./deploy` is denied: the Fixer role may run `python3`, not `deploy`. The login file
   stays closed.
3. **A subagent of the fixer** is started with `botrbac run --role Reviewer` inside the
   fixer's session. It can read, and it cannot edit or run a shell. A second subagent
   asks for `--role Deployer` inside the fixer: asking for more changes nothing, and
   `./deploy` is still denied because the fixer does not have `cmd/deploy`.
4. **Deployer** runs `./deploy` and cannot edit or write the source, and cannot run
   `python3`.
5. **Drive, connected once.** The person connects the demo Drive and allows one folder.
   A Read only assistant reads an allowed file and cannot trash it. A Read and edit
   assistant cannot read a file that was never allowed.

```mermaid
flowchart TB
    person([Person]) --> site[Local Bot RBAC site]
    site --> shop[Computer role: Shop]
    shop --> reviewer[Reviewer session]
    shop --> fixer[Fixer session]
    shop --> deployer[Deployer session]
    fixer --> subR[Subagent: Reviewer]
    fixer --> subD[Subagent asks for Deployer]
    reviewer -->|Read, Grep, Glob, LS| code[(sample calc.py)]
    fixer -->|Read, Edit, Write, python3| code
    deployer -->|Read, deploy| dist[(dist/release.txt)]
    subR -->|read only| code
    subD -->|intersection with Fixer| code
    site --> drive[Drive connected once]
    drive --> claude[Claude: Read only]
    drive --> gpt[ChatGPT: Read and edit]
```

## Roles

The computer is connected as **Shop**, the union of what the three jobs need. Each agent
is started with `botrbac run --role …`, which intersects that role with Shop. A session
started inside another one intersects again, so a subagent can only narrow.

| Role | Tools and programs | Purpose |
| --- | --- | --- |
| Shop | Read, Grep, Glob, LS, Edit, Write, Bash, `cmd/python3`, `cmd/deploy` | The computer's role: the ceiling for every session |
| Reviewer | Read, Grep, Glob, LS | Read the code. No edits, no shell |
| Fixer | Reviewer's tools, plus Edit, Write, Bash, `cmd/python3` | Fix the bug and run tests. Cannot run `deploy` |
| Deployer | Read, Bash, `cmd/deploy` | Run `./deploy`. Cannot edit source or run `python3` |

A tool is named `<agent>/<tool>`, here `claude-code/Read`, `claude-code/Edit`,
`claude-code/Bash`. A `cmd/` pattern is a program the shell may start. Anything not
listed is refused.

## How Bot RBAC prevents over-permission

The demo does not implement its own access control. Each agent asks the real CLI:

```bash
uv run botrbac --home PATH check --agent claude-code --format json
```

That is the same check a Claude Code pre-tool hook runs. `botrbac run --role NAME`
starts a session whose tools are the intersection of the computer's role, every parent
session, and `NAME`. The session id travels in `BOTRBAC_SESSION`, which child processes
inherit.

- **Least privilege per role.** Reviewer cannot edit. Fixer cannot deploy. Deployer
  cannot change source. The check is deny-by-default: a tool or program that is not in
  every role in force is refused, and the agent is told which role refused it.
- **Inheritance only narrows.** The computer is on Shop, which could deploy. The fixer
  session cannot, because Fixer has no `cmd/deploy`. A subagent that asks for Deployer
  inside the fixer still cannot deploy: the parent session stays in the intersection.
- **The hook is the middleware.** The scripted agent never edits or runs a command
  unless `botrbac check` allowed that call. A denied call is logged and skipped.
- **Protected files.** Even a role that allows Read cannot open Bot RBAC's login file
  or signing key.
- **Drive is a second surface.** Connecting Google Drive once lets every assistant use
  that connection, each at its own access level, and only for files on the allowed list.
  Read only cannot trash. A file that was not allowed is refused with `access_required`.

What this demo does not claim: Terminal roles limit which tools and programs run. They
do not hide one source file from an agent that may Read. File-level hiding of local
paths is the sandbox VM, which this demo does not start. Drive files are limited by the
allowed list.

## Plug in a real coding agent

The default agents are deterministic so the demo runs anywhere. To try the same roles
with Claude Code, run the demo with `--keep`, note the `--home` folder it used (or pass
your own Bot RBAC home after `botrbac login`), and start:

```bash
uv run botrbac --home PATH run --role Reviewer -- claude
```

Ask it to review `calc.py` in the work folder. An edit should come back blocked, with
the role named in the message. The same works for Fixer and Deployer. This path needs
Claude Code installed and is not part of the automated test.
