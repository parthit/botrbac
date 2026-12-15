"""The Activity page in plain words (terminal/present.py)."""

from scoped_drive_mcp.terminal import present


def test_actions_read_as_sentences() -> None:
    assert present.action({"tool": "claude-code/Bash", "command": "ls"})["sentence"] == (
        "Ran a command"
    )
    wrote = present.action(
        {"tool": "claude-code/Write", "command": '{"file_path": "/p/greet.py", "content": "x"}'}
    )
    assert wrote["sentence"] == "Wrote the file greet.py" and wrote["shown"] == "/p/greet.py"
    assert present.action({"tool": "claude-code/Write"})["sentence"] == "Wrote a file"
    assert present.action({"tool": "github/create_issue"})["sentence"] == (
        "Used create issue on github"
    )
    assert present.action({"tool": "claude-code/Agent"})["sentence"] == "Started a helper agent"
    assert present.agent_name("claude-code") == "Claude Code"


def test_blocked_reasons_say_what_to_do() -> None:
    why = present.blocked_because("running cmd/curl is not in role Coding limited shell")
    assert why["text"] == "The role “Coding limited shell” doesn't allow the program curl."
    assert why["role_fix"] and "cmd/curl" in why["fix"]
    assert present.blocked_because("not in role Reader")["text"].startswith("The role “Reader”")
    assert not present.blocked_because("protected file")["role_fix"]
    weird = present.blocked_because("botrbac does not run commands that use $(…)")
    assert "couldn't safely read" in weird["text"]


def test_stories_group_by_prompt_and_fold_results() -> None:
    rows = [  # newest first, as stored
        {"decision": "result", "tool": "claude-code/Bash", "tool_use_id": "t2",
         "prompt_id": "p1", "outcome": "error", "exit_code": 2, "duration_ms": 7, "ts": 5},
        {"decision": "allow", "tool": "claude-code/Bash", "tool_use_id": "t2", "prompt_id": "p1",
         "command": "ls /nope", "agent": "claude-code", "terminal": "laptop", "ts": 4},
        {"decision": "deny", "tool": "claude-code/Bash", "tool_use_id": "t1", "prompt_id": "p1",
         "reason": "running cmd/curl is not in role R", "command": "curl x", "ts": 3},
        {"decision": "prompt", "tool": "", "prompt_id": "p1", "command": "do it", "ts": 2},
        {"decision": "allow", "tool": "github/get_issue", "ts": 1},
    ]  # fmt: skip
    first, second = present.stories(rows)
    assert first["kind"] == "prompt" and first["head"]["command"] == "do it"
    assert first["agent"] == "Claude Code" and first["terminal"] == "laptop"
    assert [s["tool_use_id"] for s in first["steps"]] == ["t1", "t2"]  # in the order it happened
    assert first["blocked"] == 1 and first["failed"] == 1
    assert first["steps"][1]["outcome"] == "Failed (exit code 2, 7 ms)"
    assert first["steps"][0]["blocked"]["role_fix"]
    assert first["steps"][0]["action"]["sentence"] == "Tried to run a command"
    assert second["kind"] == "single" and second["steps"][0]["action"]["sentence"] == (
        "Used get issue on github"
    )


def test_outcome_words() -> None:
    assert present.outcome({"outcome": "ok", "duration_ms": 89}) == "Finished in 89 ms"
    assert present.outcome({"outcome": "ok", "duration_ms": 5600}) == "Finished in 5.6 s"
    assert present.outcome({"outcome": "error"}) == "Failed"
    assert present.outcome(None) == ""


def test_multi_program_block_and_quoted_role() -> None:
    why = present.blocked_because("running cmd/curl, cmd/wget is not in role 'Coding, limited'")
    assert why["text"] == "The role “Coding, limited” doesn't allow the programs curl, wget."
    assert why["add"] == ["cmd/curl", "cmd/wget"] and why["role"] == "Coding, limited"


def test_fix_link_goes_straight_to_the_role_with_the_pattern() -> None:
    from types import SimpleNamespace

    mine = SimpleNamespace(id="r_1", builtin=False)
    builtin = SimpleNamespace(id="read-only", builtin=True)
    roles = {"Mine": mine, "Read-only": builtin}
    why = present.blocked_because("running cmd/curl is not in role Mine")
    assert present.fix_link(why, "claude-code/Bash", roles) == "/terminal/roles/r_1?add=cmd/curl"
    tool = present.blocked_because("not in role 'Read-only'")
    assert present.fix_link(tool, "claude-code/Write", roles) == (
        "/terminal/roles/new?from=read-only&add=claude-code/Write"
    )
    gone = present.blocked_because("not in role Deleted")
    assert present.fix_link(gone, "x/y", roles) == "/terminal/roles"


def test_role_summary_in_words() -> None:
    lines = present.role_summary(
        ["claude-code/*", "claude-code/Read", "claude-code/Grep", "github/get_*",
         "*/read*", "cmd/git", "cmd/ls", "notion/search"]
    )  # fmt: skip
    assert lines == [
        "All of Claude Code's tools",
        "Claude Code: Read, Grep",
        "github tools starting with “get_”",
        "Any server's tools starting with “read”",
        "notion: search",
        "Shell programs: git, ls",
    ]


def test_tools_in_rows_include_refused_programs() -> None:
    rows = [
        {"decision": "allow", "tool": "claude-code/Bash"},
        {"decision": "deny", "tool": "claude-code/Bash",
         "reason": "running cmd/curl, cmd/wget is not in role R"},
        {"decision": "prompt", "tool": ""},
    ]  # fmt: skip
    assert present.tools_in(rows) == ["claude-code/Bash", "cmd/curl", "cmd/wget"]


def helper_asked(task):
    return task["helper"]["asked"]


def _hook_row(ts, **over):
    row = {"decision": "allow", "agent": "claude-code", "terminal_id": "t1",
           "agent_session_id": "s1", "prompt_id": "p1", "ts": ts}  # fmt: skip
    row.update(over)
    return row


def test_a_handoff_holds_the_helpers_later_steps() -> None:
    """ "Started a helper agent" and everything that helper did, together, oldest first,
    with the helper's MCP call through the gateway among them."""
    rows = [  # newest first, as stored
        _hook_row(9, decision="result", tool="claude-code/Task", tool_use_id="task1",
                  outcome="ok"),
        _hook_row(8, tool="claude-code/Bash", tool_use_id="after"),
        _hook_row(7, tool="github/get_issue", via="gateway", agent_id="sub-1",
                  agent_type="Explore", prompt_id=None),
        _hook_row(6, decision="deny", tool="claude-code/Bash", agent_id="sub-1",
                  agent_type="Explore", reason="running cmd/curl is not in role R"),
        _hook_row(5, tool="claude-code/Read", agent_id="sub-1", agent_type="Explore",
                  command='{"file_path": "/p/a.py"}'),
        _hook_row(4, tool="claude-code/Task", tool_use_id="task1",
                  command='{"subagent_type": "Explore", "prompt": "secret plan", '
                          '"description": "d"}'),
        _hook_row(3, decision="prompt", tool=""),
    ]  # fmt: skip
    (story,) = present.stories(rows)
    assert story["kind"] == "prompt"
    task, after = story["steps"]
    assert task["action"]["sentence"] == "Started a helper agent"
    assert task["action"]["shown"] == "Explore"  # its kind
    assert helper_asked(task) == "secret plan"  # what it was asked heads the thread
    assert task["outcome"] == "Finished"
    helper = task["helper"]
    assert helper["agent_id"] == "sub-1" and helper["label"] == "Explore"
    assert helper["blocked"] == 1 and helper["outcome"] == "Finished"
    assert [s["tool"] for s in helper["steps"]] == [
        "claude-code/Read", "claude-code/Bash", "github/get_issue",
    ]  # fmt: skip
    assert after["tool_use_id"] == "after"
    assert story["blocked"] == 1  # the helper's block counts on the card


def test_helpers_without_a_single_handoff_stand_alone() -> None:
    rows = [
        # Two helpers started at once by two Task calls: nothing says which is which...
        _hook_row(6, tool="claude-code/Read", agent_id="b", parent_agent_id="root"),
        _hook_row(5, tool="claude-code/Read", agent_id="a", parent_agent_id="root"),
        _hook_row(4, tool="claude-code/Task", agent_id="root"),
        _hook_row(4, tool="claude-code/Task", agent_id="root"),
        # ...and a helper whose handoff aged out.
        _hook_row(2, tool="claude-code/Grep", agent_id="c", parent_agent_id="gone",
                  prompt_id=None),
        # An agent id with no parent or kind is not a helper.
        _hook_row(1, tool="claude-code/LS", agent_id="main", prompt_id="p2"),
    ]  # fmt: skip
    stories = present.stories(rows)
    kinds = [(s["kind"], s.get("helper", {}).get("agent_id")) for s in stories]
    # The two stay with their prompt, as threads after its steps; the orphan is a card.
    assert kinds == [("prompt", None), ("helper", "c"), ("prompt", None)]
    assert [h["agent_id"] for h in stories[0]["threads"]] == ["a", "b"]
    assert all("helper" not in step for s in stories for step in s["steps"])
    assert stories[1]["helper"]["parent_agent_id"] == "gone"
    assert stories[1]["helper"]["label"] == "helper agent"


def test_parallel_helpers_each_get_their_own_thread() -> None:
    """Three helpers started at once: told apart by when they finished, or by their
    kind, or else kept on their prompt as threads after its steps."""
    E = {"agent_type": "Explore"}  # noqa: N806
    finished = [
        _hook_row(31, decision="result", tool="claude-code/Task", tool_use_id="T3"),
        _hook_row(30, tool="claude-code/Read", agent_id="c", **E),
        _hook_row(21, decision="result", tool="claude-code/Task", tool_use_id="T2"),
        _hook_row(20, tool="claude-code/Read", agent_id="b", **E),
        _hook_row(11, decision="result", tool="claude-code/Task", tool_use_id="T1"),
        _hook_row(10, tool="claude-code/Read", agent_id="a", **E),
        _hook_row(2, tool="claude-code/Read", agent_id="a", **E),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T3"),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T2"),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T1"),
    ]
    (story,) = present.stories(finished)
    assert {s["tool_use_id"]: s["helper"]["agent_id"] for s in story["steps"]} == {
        "T1": "a", "T2": "b", "T3": "c",
    }  # fmt: skip

    by_kind = [
        _hook_row(3, tool="claude-code/Read", agent_id="b", agent_type="Explore"),
        _hook_row(2, tool="claude-code/Read", agent_id="a", agent_type="Plan"),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T2",
                  command='{"subagent_type": "Plan"}'),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T1",
                  command='{"subagent_type": "Explore"}'),
    ]  # fmt: skip
    (story,) = present.stories(by_kind)
    assert {s["tool_use_id"]: s["helper"]["agent_id"] for s in story["steps"]} == {
        "T1": "b", "T2": "a",
    }  # fmt: skip

    running = [
        # a's newest step is the newest row, but b started second: a's thread comes first.
        _hook_row(5, tool="claude-code/Read", agent_id="a", **E),
        _hook_row(4, decision="deny", tool="claude-code/Bash", agent_id="b", reason="x", **E),
        _hook_row(3, tool="claude-code/Read", agent_id="b", **E),
        _hook_row(2, tool="claude-code/Read", agent_id="a", **E),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T2"),
        _hook_row(1, tool="claude-code/Task", tool_use_id="T1"),
    ]
    (story,) = present.stories(running)
    assert [s["tool_use_id"] for s in story["steps"]] == ["T1", "T2"]
    assert all("helper" not in s for s in story["steps"])
    assert [h["agent_id"] for h in story["threads"]] == ["a", "b"]  # on the prompt, oldest first
    assert story["blocked"] == 1


def test_a_finished_handoff_is_not_the_parent_of_later_helpers() -> None:
    rows = [
        _hook_row(9, tool="claude-code/Read", agent_id="late", agent_type="Plan"),
        _hook_row(8, tool="claude-code/Task", tool_use_id="t2"),
        _hook_row(5, decision="result", tool="claude-code/Task", tool_use_id="t1"),
        _hook_row(3, tool="claude-code/Read", agent_id="early", agent_type="Plan"),
        _hook_row(1, tool="claude-code/Task", tool_use_id="t1"),
    ]  # fmt: skip
    (story,) = present.stories(rows)
    first, second = story["steps"]
    assert first["helper"]["agent_id"] == "early"
    assert second["helper"]["agent_id"] == "late"


def test_helpers_naming_each_other_as_parent_still_render() -> None:
    """Agent ids come from the agent: two helpers that each claim the other started
    them (same times, each with a handoff step) must not loop the page."""
    a = {"agent_id": "a", "parent_agent_id": "b"}
    b = {"agent_id": "b", "parent_agent_id": "a"}
    rows = [
        _hook_row(1, tool="claude-code/Read", **a),
        _hook_row(1, tool="claude-code/Read", **b),
        _hook_row(1, tool="claude-code/Task", tool_use_id="ta", **a),
        _hook_row(1, tool="claude-code/Task", tool_use_id="tb", **b),
    ]
    stories = present.stories(rows)
    linked = [s["helper"]["agent_id"] for st in stories for s in present._all(st["steps"])
              if s.get("helper")]  # fmt: skip
    assert len(linked) <= 1  # at most one of the two links; never both
    shown = sum(len(list(present._all(st["steps"]))) for st in stories)
    shown += sum(len(list(present._all(h["steps"]))) for st in stories
                 for h in st.get("threads", []))  # fmt: skip
    assert shown == 4  # every row once


def _nesting(steps) -> int:
    return max((1 + _nesting(s["helper"]["steps"]) for s in steps if s.get("helper")), default=0)


def test_a_long_chain_of_helpers_is_not_nested_past_the_cap() -> None:
    """Audit 2026-12-07: about 120 chained helpers made the Activity page's templates
    recurse past their limit. Nesting stops at MAX_HELPER_DEPTH; the rest of the chain
    is still shown, each row once."""
    chain = 130
    rows = [_hook_row(0, tool="claude-code/Task", tool_use_id="t-main")]
    for n in range(chain):
        parent = {"parent_agent_id": f"h{n - 1}"} if n else {"agent_type": "general"}
        rows.append(
            _hook_row(2 * n + 1, tool="claude-code/Task", tool_use_id=f"t{n}",
                      agent_id=f"h{n}", **parent)
        )  # fmt: skip
    rows.reverse()  # newest first, as stored
    stories = present.stories(rows)
    depth = max(_nesting(st["steps"]) for st in stories)
    depth = max([depth, *(1 + _nesting(h["steps"]) for st in stories
                          for h in st.get("threads", []))])  # fmt: skip
    assert 1 < depth <= present.MAX_HELPER_DEPTH <= 20
    shown = sum(len(list(present._all(st["steps"]))) for st in stories)
    shown += sum(len(list(present._all(h["steps"]))) for st in stories
                 for h in st.get("threads", []))  # fmt: skip
    assert shown == chain + 1
