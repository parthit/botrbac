"""Organizations in the real app (org_pages.py): every page and form, as every kind of
person, with activity made by real calls of real connections."""

import csv
import html
import io
import re
import time
import uuid
from pathlib import Path

import pytest

from botrbac_server import org_pages
from botrbac_server.orgs import TERMINAL, conn_id
from tests.dash import client, csrf, login, sign_in
from tests.orgs_helpers import PAIRS, TREE, mail, may_see
from tests.terminal_helpers import bearer, connect_terminal
from tests.test_multi_user import _app, _grok, _mcp


class Site:
    """The app with both organizations of tests/orgs_helpers.py, made through its forms."""

    def __init__(self, app, oauth, people=tuple(TREE)) -> None:
        self.app, self.oauth, self.orgs = app, oauth, app.state.orgs
        self.org, self.mid, self.c, self.bot = {}, {}, {}, {}
        for who in people:
            self.enter(who)
            org, manager, title, admin = TREE[who]
            if manager is None:
                made = self.post(who, "/orgs/create", name=org, title=title)
                self.org[org] = made.headers["location"].rpartition("/")[2]
            else:
                self.invite(manager, who, title, admin)
                self.accept(who)
            self.mid[who] = self.orgs.access(mail(who), self.org[org]).me
            self.connect(who)

    def enter(self, who: str) -> None:
        self.oauth.accounts[f"{who}-code"] = (mail(who), True)
        self.c[who] = client(self.app)
        assert login(self.c[who], f"{who}-code").status_code == 303

    def org_of(self, who: str) -> str:
        return self.org[TREE[who][0]]

    def get(self, who: str, path: str, **kwargs):
        return self.c[who].get(path, **kwargs)

    def post(self, who: str, path: str, **form):
        c = self.c[who]
        return c.post(path, data={"csrf": csrf(c, "/orgs"), **form})

    def invite(self, by: str, who: str, title: str = "", admin: bool = False):
        # The person at the top invites, so a manager who is no admin can have reports.
        top = next(w for w, t in TREE.items() if t[0] == TREE[by][0] and t[1] is None)
        form = {"email": mail(who), "manager": self.mid[by], "title": title}
        sent = self.post(
            top, f"/orgs/{self.org_of(by)}/invite", **form, **({"admin": "1"} if admin else {})
        )
        assert sent.status_code == 303

    def invited(self, who: str) -> str:
        """The address of their invite, as the Inbox gives it."""
        found = re.search(r'href="(/orgs/invite/[^"]+)"', self.get(who, "/orgs").text)
        assert found
        return found[1]

    def accept(self, who: str):
        page = self.invited(who)
        terms = re.search(r'name="terms" value="([^"]+)"', self.get(who, page).text)[1]
        return self.post(who, f"{page}/accept", terms=terms)

    def connect(self, who: str) -> None:
        self.bot[who] = _grok(self.c[who], f"Bot of {who}")
        org = self.org_of(who)
        page = self.get(who, f"/orgs/{org}/you").text
        conn = re.search(r'name="connection" value="([^"]+)"', page)[1]
        self.post(who, f"/orgs/{org}/you/assign", connection=conn)

    def act(self, who: str, tool: str = "list_allowed", **arguments) -> dict:
        return _mcp(self.c[who], self.bot[who], tool, **arguments)

    def people(self, who: str) -> str:
        return f"/orgs/{self.org_of(who)}/people/{self.mid[who]}"

    def feed(self, who: str, **q):
        return self.get(who, f"/orgs/{self.org_of(who)}/activity", params=q)

    def export(self, who: str, **q) -> list[dict[str, str]]:
        r = self.get(who, f"/orgs/{self.org_of(who)}/activity/export", params=q)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        return list(csv.DictReader(io.StringIO(r.text)))


@pytest.fixture(autouse=True)
def _no_limits(monkeypatch):
    monkeypatch.setattr("botrbac_server.dashboard.ORG_EXPORT_LIMIT", 10_000)
    monkeypatch.setattr("botrbac_server.dashboard.DASHBOARD_LIMIT", 10_000, raising=False)


@pytest.fixture
def make(world, memstore, oauth):
    return lambda *people: Site(_app(world, memstore, oauth), oauth, people or tuple(TREE))


def test_every_viewer_and_target_on_every_page(make) -> None:
    site = make()
    for who in TREE:
        site.act(who)
        site.get(who, "/orgs")  # shows, and so clears, what the last form said
    gone = {site.get("root", f"/orgs/{site.org['Acme']}/people/mem_never_was_one").text}
    for viewer, target in PAIRS:
        org, mid = site.org_of(target), site.mid[target]
        agent = next(iter(site.orgs.read(org)["members"][mid]["conns"]))
        answers = [
            site.get(viewer, path)
            for path in (
                f"/orgs/{org}/people/{mid}",
                f"/orgs/{org}/activity?person={mid}",
                f"/orgs/{org}/activity?agent={agent}",
                f"/orgs/{org}/activity?person={mid}&agent={agent}",
                f"/orgs/{org}/activity/export?person={mid}",
                f"/orgs/{org}/activity/export?agent={agent}",
            )
        ]
        want = 200 if may_see(viewer, target) else 404
        assert [r.status_code for r in answers] == [want] * 6, (viewer, target)
        if want == 404:
            assert all(mail(target) not in r.text for r in answers)
            # The very page a made-up id gets, whatever the reason.
            gone |= {r.text for r in answers}
    # The menu around it is the viewer's own; the page is one and the same.
    assert len({page.partition("<main")[2].partition("</main>")[0] for page in gone}) == 1

    # What a person gets without asking for anyone: exactly themselves and those below.
    for viewer in TREE:
        seen = {t for t in TREE if may_see(viewer, t)}
        assert {r["person"] for r in site.export(viewer)} == {mail(t) for t in seen}
        tree = site.get(viewer, f"/orgs/{site.org_of(viewer)}").text
        for t in TREE:
            assert (f"/people/{site.mid[t]}" in tree) is (t in seen and t != viewer)
            assert (f"Bot of {t}<" in tree) is (t in seen)


def test_guessed_ids_on_every_form(make) -> None:
    """A stranger, a member of another organization and someone below, on every POST."""
    site = make()
    org, victim = site.org["Acme"], site.mid["lead"]
    site.invite("lead", "stranger")
    invite = next(iter(site.orgs.read(org)["invites"]))
    conn = next(iter(site.orgs.read(org)["members"][victim]["conns"]))
    before = site.orgs.read(org)
    site.enter("outsider")
    forms = [
        (f"/orgs/{org}/invite", {"email": "x@example.com", "manager": victim}),
        (f"/orgs/{org}/invites/{invite}/cancel", {}),
        (f"/orgs/{org}/people/{victim}/move", {"manager": site.mid["root"]}),
        (f"/orgs/{org}/people/{victim}/edit", {"title": "x", "admin": "1"}),
        (f"/orgs/{org}/people/{victim}/remove", {}),
        (f"/orgs/{org}/people/{victim}/hand-over", {}),
        (f"/orgs/{org}/people/{victim}/anything", {}),
        (f"/orgs/{org}/hand-over", {"member": victim}),
        (f"/orgs/{org}/settings", {"name": "Mine", "names": "1"}),
        (f"/orgs/{org}/delete", {}),
        (f"/orgs/{org}/you/assign", {"connection": conn}),
        (f"/orgs/{org}/you/unassign", {"connection": conn}),
        (f"/orgs/{org}/you/leave", {}),
        (f"/orgs/invite/{invite}/accept", {"terms": "x"}),
        (f"/orgs/invite/{invite}/decline", {}),
    ]
    posts = [r for r in org_pages.org_routes(site.orgs, _kit()) if "POST" in r.methods]
    assert all(any(r.path_regex.match(path) for path, _ in forms) for r in posts[1:])
    for who in ("outsider", "gtop"):
        for path, form in forms:
            assert site.post(who, path, **form).status_code == 404, (who, path)
        for path in ("", "/activity", "/activity/export", "/you", "/settings"):
            assert site.get(who, f"/orgs/{org}{path}").status_code == 404
        assert site.get(who, f"/orgs/invite/{invite}").status_code == 404
    # From below and beside: refused, and nothing changed.
    for who in ("junior", "dir2"):
        for path, form in forms:
            if "/you/" not in path:
                site.post(who, path, **form)
        assert site.get(who, f"/orgs/{org}/settings").status_code == 404
    assert site.orgs.read(org) == before
    # Without a session, and without the form's token.
    nobody = client(site.app)
    for path, form in forms:
        assert nobody.post(path, data=form).status_code in (303, 401, 403)
        assert site.c["root"].post(path, data=form).status_code == 403
    assert "/login" in nobody.get(f"/orgs/{org}/activity/export").headers["location"]
    assert site.orgs.read(org) == before


def _kit():
    same = lambda handler: handler  # noqa: E731
    return org_pages.OrgKit(same, same, lambda *a, **k: None, lambda *a, **k: None)


def test_an_assistant_token_opens_no_page(make) -> None:
    site = make("root", "dir")
    c = client(site.app)
    for path in ("", "/activity", "/activity/export", "/you"):
        r = c.get(
            f"/orgs/{site.org['Acme']}{path}",
            headers={"Authorization": f"Bearer {site.bot['root']}"},
        )
        assert r.status_code == 303 and "/login" in r.headers["location"]
    tools = c.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Authorization": f"Bearer {site.bot['root']}",
            "Accept": "application/json, text/event-stream",
        },
    ).text
    assert "org_" not in tools and "organization" not in tools.lower()


def test_the_feed_says_who_what_and_whether(make) -> None:
    site = make("root", "dir", "lead")
    denied = site.act("lead", "read_file", file_id="drive-secret-id")
    assert denied["isError"]
    site.act("lead")
    rows = site.export("root", person=site.mid["lead"], outcome="deny")
    assert [(r["person"], r["agent"], r["action"], r["outcome"]) for r in rows] == [
        (mail("lead"), "Bot of lead", "Read file", "Denied")
    ]
    assert re.fullmatch(r"File [0-9a-f]{8}", rows[0]["resource"])
    page = site.feed("root").text
    assert "drive-secret-id" not in page and "Bot of lead" in page and "Denied" in page
    allowed = site.export("root", action="list_allowed")
    assert [(r["person"], r["outcome"]) for r in allowed] == [(mail("lead"), "Allowed")]
    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert len(site.export("root", outcome="deny", **{"from": today, "to": today})) == 1
    assert site.export("root", to="2020-01-01") == []
    for odd in ({"before": "nan"}, {"before": "x"}, {"from": "9999-12-31", "to": "9999-12-31"}):
        assert site.feed("root", **odd).status_code == 200


def test_every_look_and_export_is_written_down_first(make, monkeypatch) -> None:
    site = make("root", "dir", "lead")
    site.feed("root", person=site.mid["lead"])
    site.export("dir")
    you = site.get("lead", f"/orgs/{site.org['Acme']}/you").text
    looked = re.findall(r"<b>([^<]+)</b> (Viewed|Exported)", you)
    assert looked == [(mail("dir"), "Exported"), (mail("root"), "Viewed")]
    # Looking at oneself is nobody's news, and a guess of the browser is no look.
    site.feed("lead")
    for page in ("", "/activity", f"/people/{site.mid['lead']}"):
        guess = site.get(
            "root", f"/orgs/{site.org['Acme']}{page}", headers={"sec-purpose": "prefetch"}
        )
        assert guess.status_code == 503 and guess.text == ""
    assert site.get("lead", f"/orgs/{site.org['Acme']}/you").text.count("Viewed") == 1
    # The tree and a person's page say when someone was last active: a look as well.
    site.get("root", f"/orgs/{site.org['Acme']}")
    site.get("root", f"/orgs/{site.org['Acme']}/people/{site.mid['lead']}")
    assert "Viewed 3 times" in site.get("lead", f"/orgs/{site.org['Acme']}/you").text
    assert "Exported activity" in site.feed("root").text

    # If it cannot be written, nothing is shown.
    def broken(*_args, **_kwargs):
        raise RuntimeError("the store is down")

    monkeypatch.setattr("botrbac_server.org_activity.log_rows", broken)
    for path in ("activity", "activity/export"):
        try:
            r = site.get("root", f"/orgs/{site.org['Acme']}/{path}?person={site.mid['lead']}")
        except RuntimeError:
            continue
        assert r.status_code >= 500 and "Bot of lead" not in r.text


def test_moves_and_removals_count_from_the_next_request(make) -> None:
    site = make("root", "dir", "lead", "dir2")
    org, lead = site.org["Acme"], site.mid["lead"]
    site.post("root", f"/orgs/{org}/people/{lead}/move", manager=site.mid["dir2"])
    assert site.get("dir", site.people("lead")).status_code == 404
    assert site.get("dir2", site.people("lead")).status_code == 200
    site.post("root", f"/orgs/{org}/people/{site.mid['dir2']}/remove")
    for path in ("", "/activity", "/activity/export"):  # /you: the last test
        assert site.get("dir2", f"/orgs/{org}{path}").status_code == 404
    inbox = html.unescape(site.get("dir2", "/inbox").text)
    assert "You were removed from Acme" in inbox
    count = len(site.export("root", person=site.mid["dir2"]))
    site.act("dir2")
    assert len(site.export("root", person=site.mid["dir2"])) == count


def test_a_session_that_ended_sees_nothing(make) -> None:
    site = make("root", "dir")
    kept = dict(site.c["root"].cookies)
    site.post("root", "/logout")
    stolen = client(site.app)
    stolen.cookies.update(kept)
    for path in ("", "/activity", "/activity/export", "/you", "/settings"):
        r = stolen.get(f"/orgs/{site.org['Acme']}{path}")
        assert r.status_code == 303 and "/login" in r.headers["location"]


def test_a_revoked_connection_ends(make) -> None:
    site = make("root", "dir")
    (held,) = site.orgs.connections_of(mail("dir"))
    site.post("dir", "/oauth/grants/revoke", grant_id=held["ref"])
    conns = site.orgs.read(site.org["Acme"])["members"][site.mid["dir"]]["conns"]
    assert conns[held["id"]]["ended"]
    assert "Disconnected" in site.get("root", site.people("dir")).text


def test_a_computer(make) -> None:
    site = make("root", "dir")
    c, org = site.c["dir"], site.org["Acme"]
    issued = connect_terminal(c, name="work laptop")
    (terminal,) = site.app.state.terminal.terminals.for_person(mail("dir"))

    def send(**over) -> None:
        row = {
            "event_id": uuid.uuid4().hex,
            "ts": time.time(),
            "agent": "claude-code",
            "tool": "claude-code/Bash",
            "decision": "allow",
            "reason": "because-private",
            "command": "cat private-notes",
            **over,
        }
        r = c.post("/api/terminal/audit", json={"rows": [row]}, headers=bearer(issued))
        assert r.json()["accepted"] == 1, r.text

    send()
    cid = conn_id(TERMINAL, terminal.id)
    site.post("dir", f"/orgs/{org}/you/assign", connection=cid)
    send(ts=time.time() - 600)
    send(decision="deny")
    rows = site.export("root", agent=cid)
    assert [(r["agent"], r["action"], r["resource"], r["outcome"]) for r in rows] == [
        ("claude-code on work laptop", "claude-code/Bash", "Computer", "Denied")
    ]
    kept = str(site.app.state.orgs.store.scan_keys("org:"))
    page = site.feed("root", agent=cid).text
    assert "private" not in page + kept
    site.post("dir", f"/terminal/t/{terminal.id}/revoke")
    conns = site.orgs.read(org)["members"][site.mid["dir"]]["conns"]
    assert conns[cid]["ended"]


def test_untrusted_text_is_escaped_everywhere(make) -> None:
    site = make("root", "dir")
    org, evil = site.org["Acme"], '<img src=x onerror="alert(1)">'
    bot = _grok(site.c["dir"], evil)
    held = site.orgs.connections_of(mail("dir"))
    conn = next(c["id"] for c in held if "img" in c["name"])
    site.post("dir", f"/orgs/{org}/you/assign", connection=conn)
    _mcp(site.c["dir"], bot, "read_file", file_id=evil)
    site.post("root", f"/orgs/{org}/people/{site.mid['dir']}/edit", title=evil, admin="1")
    site.post("root", f"/orgs/{org}/settings", name=evil, title=evil, names="1")
    for who in ("root", "dir"):
        for path in (
            "/orgs",
            "/inbox",
            "/activity",
            f"/orgs/{org}",
            f"/orgs/{org}/activity",
            f"/orgs/{org}/activity?action={evil}&from={evil}",
            f"/orgs/{org}/you",
            f"/orgs/{org}/people/{site.mid['dir']}",
        ):
            page = site.get(who, path)
            assert "<img src=x" not in page.text, path


def test_the_export_runs_nothing_in_a_spreadsheet(make) -> None:
    site = make("root", "dir")
    bot = _grok(site.c["dir"], "=HYPERLINK(1)")
    conn = next(c["id"] for c in site.orgs.connections_of(mail("dir")) if "HYPER" in c["name"])
    site.post("dir", f"/orgs/{site.org['Acme']}/you/assign", connection=conn)
    _mcp(site.c["dir"], bot, "list_allowed")
    assert [r["agent"] for r in site.export("root", agent=conn)][:1] == ["'=HYPERLINK(1)"]


def test_names_setting_end_to_end(make, world) -> None:
    site = make("root")
    world.roots[mail("root")] = "root-root"
    world.add("root-root", "My Drive", "application/vnd.google-apps.folder", [], owner=mail("root"))
    world.add("plan", "Secret plan.txt", "text/plain", ["root-root"], b"words", owner=mail("root"))
    assert site.post("root", "/grant", file_id="plan").status_code == 303
    site.get("root", "/files")  # shows, and so clears, "Allowed “Secret plan.txt”"
    assert not site.act("root", "read_file", file_id="plan")["isError"]
    assert "Secret plan" not in site.feed("root").text
    org = site.org["Acme"]
    site.post("root", f"/orgs/{org}/settings", name="Acme", names="1")
    assert "Secret plan" not in site.feed("root").text
    site.act("root", "read_file", file_id="plan")
    assert "Secret plan.txt" in site.feed("root").text
    site.post("root", f"/orgs/{org}/settings", name="Acme")
    assert "Secret plan" not in site.feed("root").text
    assert "words" not in str(site.export("root"))


def test_someone_in_no_organization_sees_no_change(make, memstore) -> None:
    site = make("root")
    site.enter("other")
    page = site.get("other", "/overview").text
    assert ">Organizations<" not in page and 'href="/orgs"' not in page
    bot = _grok(site.c["other"], "Private bot")
    _mcp(site.c["other"], bot, "list_allowed")
    assert not [k for k in memstore.scan_keys("") if "org:" in k and mail("other") in k]
    assert 'href="/orgs"' in site.get("root", "/overview").text


def test_the_invite_says_it_all_and_waits_in_the_inbox(make) -> None:
    site = make("root", "dir")
    site.enter("lead")
    site.invite("dir", "lead", "Team lead")
    assert "invited you to Acme" in html.unescape(site.get("lead", "/inbox").text)
    page = html.unescape(site.get("lead", site.invited("lead")).text)
    for said in (mail("root"), mail("dir"), "Team lead", "hidden", "90 days", "30 more days"):
        assert said in page, said
    # Only signed in, and only with the terms as they are now.
    r = site.post("lead", f"{site.invited('lead')}/accept", terms="old")
    assert r.headers["location"] == site.invited("lead")
    assert len(site.orgs.read(site.org["Acme"])["members"]) == 2
    site.accept("lead")
    assert len(site.orgs.read(site.org["Acme"])["members"]) == 3


def test_my_data_has_it_and_deleting_the_account_takes_it(make, memstore) -> None:
    site = make("root", "dir", "lead")
    site.act("dir")
    site.feed("root")
    data = site.get("dir", "/settings/data.json").json()["organizations"]
    assert data[0]["who_can_see_you"] == [mail("root")]
    assert data[0]["looked_at_by"][0]["who"] == mail("root")
    assert "list_allowed" in {r["action"] for r in data[0]["activity"]}

    done = site.post("dir", "/settings/delete", email=mail("dir"))
    assert done.status_code in (200, 303), done.text
    record = site.orgs.read(site.org["Acme"])
    assert mail("dir") not in str(record)
    assert record["members"][site.mid["lead"]]["manager"] == site.mid["root"]
    assert not [k for k in memstore.scan_keys("") if site.mid["dir"] in k]


def test_signed_out_people_come_back_to_the_invite(make) -> None:
    site = make("root")
    nobody = client(site.app)
    r = nobody.get("/orgs/invite/inv_aaaaaaaaaaaa")
    assert r.status_code == 303 and "/login" in r.headers["location"]
    assert sign_in(nobody, "root-code").status_code == 303


def test_after_being_removed_one_page_is_left(make) -> None:
    site = make("root", "dir", "lead")
    org, lead = site.org["Acme"], site.mid["lead"]
    site.post("root", f"/orgs/{org}/people/{lead}/remove")
    site.export("root", person=lead)
    page = site.get("lead", f"/orgs/{org}/you")
    assert page.status_code == 200
    assert "You are no longer in it" in page.text
    assert f"<b>{mail('root')}</b> Exported" in page.text
    assert mail("dir2") not in page.text
    assert f"/orgs/{org}/you" in site.get("lead", "/orgs").text
    for path in ("", "/activity", "/activity/export", "/settings", f"/people/{lead}"):
        assert site.get("lead", f"/orgs/{org}{path}").status_code == 404


def test_the_feed_and_the_export_say_when_rows_were_dropped(make, monkeypatch) -> None:
    site = make("root", "dir", "lead", "dir2")
    assert "Some older activity is gone" not in site.feed("root").text
    monkeypatch.setattr("botrbac_server.org_activity.MAX_ROWS", 3)
    monkeypatch.setattr("botrbac_server.org_activity.CAP_CHANCE", 1)
    for _ in range(6):
        site.act("lead")
    notice = r'(?s)id="dropped".*?<b>' + re.escape(mail("lead"))
    assert re.search(notice, site.feed("root").text)
    assert re.search(notice, site.feed("dir").text)
    assert "Some older activity is gone" not in site.feed("dir2").text
    path = f"/orgs/{site.org['Acme']}/activity/export"
    assert "Too many to keep" in site.get("root", path).text
    assert "Too many to keep" not in site.get("dir2", path).text


def test_tasks_and_handoffs_show_as_actions_and_never_their_words(make, memstore) -> None:
    site = make("root", "dir", "lead")
    (held,) = site.orgs.connections_of(mail("lead"))
    for part in ("tasks", "tasks_create", "tasks_claim", "handoffs", "handoffs_send"):
        assert site.app.state.handoffs.switch(mail("lead"), held["ref"], part, True)
    site.post("root", f"/orgs/{site.org['Acme']}/settings", name="Acme", names="1")
    said = "zebra-private-words"
    assert not site.act("lead", "add_task", title=said, detail=said)["isError"]
    site.act("lead", "create_handoff", to=mail("gtop"), title=said, brief=said)
    site.act("lead", "get_handoff", handoff_id=said)
    rows = site.export("root", person=site.mid["lead"])
    assert {"Add task", "Create handoff", "Get handoff"} <= {r["action"] for r in rows}
    for text in (site.feed("root").text, site.get("root", site.people("lead")).text, str(rows)):
        assert said not in text and mail("gtop") not in text
    for key in memstore.scan_keys("org:"):
        if key.startswith(("org:log:", "org:kept:", "org:denied:")):
            assert said not in str(memstore.lrange(key, 0, -1))


@pytest.mark.parametrize("kind", ["app", "computer"])
def test_one_failed_clean_up_does_not_keep_a_connection_in_the_organization(
    make, monkeypatch, kind
) -> None:
    site = make("root", "dir")
    if kind == "computer":
        connect_terminal(site.c["dir"], name="laptop")
    held = next(
        c
        for c in site.orgs.connections_of(mail("dir"))
        if (c["kind"] == TERMINAL) == (kind != "app")
    )
    org = site.org["Acme"]
    site.orgs.assign(mail("dir"), org, held["id"])
    asked = []

    def broken(email: str, agent_id: str) -> None:
        asked.append((email, agent_id))
        raise RuntimeError("the store is away")

    monkeypatch.setattr(site.app.state.handoffs, "forget_assistant", broken)
    if kind == "app":
        site.post("dir", "/oauth/grants/revoke", grant_id=held["ref"])
    else:
        assert site.app.state.terminal.terminals.revoke(mail("dir"), held["ref"])
    assert asked == [(mail("dir"), held["ref"])]
    assert site.orgs.read(org)["members"][site.mid["dir"]]["conns"][held["id"]]["ended"]


def test_the_menu_makes_room_for_one_link_more(make) -> None:
    """Without this, Sign out was cut off in windows from 1101 to 1280 pixels wide."""
    site = make("root")
    assert '<a href="/orgs"' in site.get("root", "/inbox").text
    css = (Path(org_pages.__file__).parent / "templates" / "app.css").read_text()
    assert '#site-nav:has(> a[href="/orgs"]) > a { padding: 0 5px; font-size: 14px; }' in css
