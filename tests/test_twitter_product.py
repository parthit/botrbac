"""Tests for the five X (Twitter) product features:
1. Draft-then-approve posting queue
2. Live alerts (follows, likes, replies/mentions via X API v2 + sweep cron)
3. Transparent 0-100 account checkup score
4. Feed auto-poster (RSS/Atom + GitHub releases with dedupe + SSRF guard)
5. Link/phishing safety check (redirects, punycode, lookalikes, Safe Browsing)
Plus sample/demo mode for all new dashboard pages.
"""

from datetime import UTC, datetime, timedelta

import pytest

from scoped_drive_mcp.policy import AGENT_ROLE_TOOLS, TWITTER_TOOLS
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.twitter_alerts import (
    ALERT_FOLLOW,
    ALERT_LIKE,
    ALERT_MENTION,
    ALERT_REPLY,
    AlertStore,
    poll_account_alerts,
)
from scoped_drive_mcp.twitter_checkup import compute_checkup
from scoped_drive_mcp.twitter_drafts import (
    DRAFT_DISCARDED,
    DRAFT_PENDING,
    DRAFT_PUBLISHED,
    DraftQueue,
)
from scoped_drive_mcp.twitter_feeds import (
    FEED_GITHUB,
    FEED_RSS,
    FeedItem,
    FeedStore,
    is_safe_public_url,
    normalize_github_repo,
    parse_github_releases,
    parse_rss_or_atom,
    poll_feeds,
    render_template,
)
from scoped_drive_mcp.twitter_links import (
    VERDICT_CAUTION,
    VERDICT_DANGEROUS,
    VERDICT_SAFE,
    check_link,
    check_post_links,
    extract_urls,
)
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login
from tests.test_twitter import (
    BOB,
    ME,
    READ,
    WITH_POST,
    FakeTwitter,
    FakeTwitterApi,
    FakeTwitterOAuth,
    allow,
    call,
    connect,
    set_actions,
)

# ---- Extended FakeTwitter for mentions, followers, likes, and full profile ----------


class RichFakeTwitter(FakeTwitter):
    def __init__(self) -> None:
        super().__init__()
        now = datetime.now(UTC)
        self.users[ME].update(
            {
                "description": "Building open-source MCP guardrails and developer tools.",
                "location": "San Francisco, CA",
                "url": "https://botrbac.com",
                "profile_image_url": "https://pbs.twimg.com/profile_images/1/avatar.jpg",
                "profile_banner_url": "https://pbs.twimg.com/profile_banners/1/banner",
                "protected": False,
                "public_metrics": {
                    "followers_count": 1000,
                    "following_count": 200,
                    "tweet_count": 150,
                },
            }
        )
        self.posts["2001"] = {
            "id": "2001",
            "author_id": ME,
            "text": "Shipping Bot RBAC draft approval queue today! What do you think?",
            "created_at": (now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 25,
                "reply_count": 4,
                "retweet_count": 3,
                "quote_count": 1,
            },
        }
        self.posts["2002"] = {
            "id": "2002",
            "author_id": ME,
            "text": "@bob Thanks for the feedback on the release!",
            "created_at": (now - timedelta(days=3)).isoformat().replace("+00:00", "Z"),
            "referenced_tweets": [{"type": "replied_to", "id": "1001"}],
            "public_metrics": {
                "like_count": 8,
                "reply_count": 2,
                "retweet_count": 0,
                "quote_count": 0,
            },
        }
        self.mentions: list[dict] = [
            {
                "id": "3001",
                "author_id": BOB,
                "text": "@owner Love the new draft queue!",
                "created_at": (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "referenced_tweets": [{"type": "replied_to", "id": "2001"}],
            },
            {
                "id": "3002",
                "author_id": BOB,
                "text": "Check out @owner's open-source project",
                "created_at": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            },
        ]
        self.followers: list[dict] = [self.users[BOB]]
        self.likers: dict[str, list[dict]] = {"2001": [self.users[BOB]]}

    def factory(self, token: str) -> "RichFakeTwitterApi":
        return RichFakeTwitterApi(self, token)


class RichFakeTwitterApi(FakeTwitterApi):
    world: RichFakeTwitter

    def me_profile(self) -> dict:
        self._check("me_profile")
        return {"data": self.world.users[ME]}

    def user_mentions(
        self, user_id: str, max_results: int = 20, since_id: str | None = None
    ) -> dict:
        self._check("user_mentions", user_id, since_id)
        items = [m for m in self.world.mentions if not since_id or int(m["id"]) > int(since_id)]
        return self._page(items[:max_results])

    def user_followers(self, user_id: str, max_results: int = 50) -> dict:
        self._check("user_followers", user_id)
        return {"data": list(self.world.followers)[:max_results]}

    def post_liking_users(self, post_id: str, max_results: int = 50) -> dict:
        self._check("post_liking_users", post_id)
        return {"data": list(self.world.likers.get(post_id, []))[:max_results]}


@pytest.fixture
def rich_x() -> RichFakeTwitter:
    return RichFakeTwitter()


@pytest.fixture
def rich_oauth(rich_x: RichFakeTwitter) -> FakeTwitterOAuth:
    oauth = FakeTwitterOAuth(rich_x)
    oauth.grant = WITH_POST
    return oauth


@pytest.fixture
def x_client(world, p2_settings, memstore, oauth, rich_x, rich_oauth):
    settings = make_settings(
        **{
            **p2_settings.model_dump(),
            "twitter_allow_post": True,
            "cron_secret": "super-secret-cron-token-1234",
        }
    )
    app = build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _t: world.as_user(OWNER_EMAIL),
        oauth=oauth,
        twitter_api_factory=rich_x.factory,
        twitter_oauth=rich_oauth,
    )
    with client(app) as c:
        login(c)
        yield c


# ---- 1. Draft-then-approve queue tests ----------------------------------------------


def test_draft_queue_lifecycle() -> None:
    q = DraftQueue(MemoryStore())
    d = q.create("  hello queue  ", created_by="Claude", source="assistant")
    assert d.status == DRAFT_PENDING and d.text == "hello queue"
    assert q.pending_count() == 1

    edited = q.edit(d.id, "updated copy")
    assert edited is not None and edited.text == "updated copy"

    pub = q.mark_published(d.id, post_id="999", post_url="https://x.com/owner/status/999")
    assert pub is not None and pub.status == DRAFT_PUBLISHED and pub.post_id == "999"
    assert q.pending_count() == 0
    # Settled drafts cannot be edited or discarded.
    assert q.edit(d.id, "too late") is None
    assert q.discard(d.id) is None

    d2 = q.create("discard me")
    disc = q.discard(d2.id)
    assert disc is not None and disc.status == DRAFT_DISCARDED

    with pytest.raises(ValueError, match="empty"):
        q.create("   ")
    with pytest.raises(ValueError, match="280"):
        q.create("x" * 281)


def test_draft_dashboard_create_edit_discard_and_approve(x_client, rich_x) -> None:
    connect(x_client)
    set_actions(x_client, "read", "search", "post")
    token = csrf(x_client, "/x")

    # Dashboard create
    r = x_client.post(
        "/x/drafts/create",
        data={"csrf": token, "text": "Dashboard draft 1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    drafts = call(x_client, "twitter_list_drafts")["structuredContent"]["drafts"]
    assert len(drafts) == 1
    did = drafts[0]["id"]

    # Edit draft
    r = x_client.post(
        f"/x/drafts/{did}/edit",
        data={"csrf": token, "text": "Dashboard draft 1 (edited)"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert call(x_client, "twitter_list_drafts")["structuredContent"]["drafts"][0]["text"] == (
        "Dashboard draft 1 (edited)"
    )

    # Approve & publish
    r = x_client.post(
        f"/x/drafts/{did}/approve",
        data={"csrf": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert len(rich_x.created) == 1
    assert rich_x.created[0]["text"] == "Dashboard draft 1 (edited)"

    # Queue via MCP, then discard in dashboard
    queued = call(x_client, "twitter_create_post", role="editor", text="MCP draft")[
        "structuredContent"
    ]
    assert queued["status"] == "queued" and len(rich_x.created) == 1
    r = x_client.post(
        f"/x/drafts/{queued['draft_id']}/discard",
        data={"csrf": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert len(rich_x.created) == 1
    assert call(x_client, "twitter_list_drafts")["structuredContent"]["pending_count"] == 0


# ---- 2. Live alerts tests -----------------------------------------------------------


def test_alerts_poll_since_id_followers_and_likes(rich_x) -> None:
    store = AlertStore(MemoryStore())
    api = rich_x.factory("x-access-1")
    record = {"user_id": ME, "username": "owner", "scp": READ}

    # First poll: captures mentions/replies immediately, seeds existing followers & likes.
    res1 = poll_account_alerts(api, store, record)
    assert res1["new_count"] == 2
    kinds = {a.kind for a in store.list()}
    assert kinds == {ALERT_REPLY, ALERT_MENTION}

    # Add a new follower, a new like, and a new mention.
    rich_x.followers.append({"id": "3", "username": "carol", "name": "Carol"})
    rich_x.likers["2001"].append({"id": "4", "username": "dave", "name": "Dave"})
    rich_x.mentions.append(
        {
            "id": "3003",
            "author_id": "3",
            "text": "@owner nice work!",
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
    )

    res2 = poll_account_alerts(api, store, record)
    assert res2["new_count"] == 3
    all_kinds = {a.kind for a in store.list()}
    assert {ALERT_FOLLOW, ALERT_LIKE, ALERT_REPLY, ALERT_MENTION} <= all_kinds

    # Running again without new events produces 0 new alerts (since_id + seen sets work).
    res3 = poll_account_alerts(api, store, record)
    assert res3["new_count"] == 0

    assert store.unread_count() == 5
    assert store.mark_all_read() == 5
    assert store.unread_count() == 0


def test_alerts_graceful_without_optional_scopes(rich_x) -> None:
    store = AlertStore(MemoryStore())
    api = rich_x.factory("x-access-1")
    record = {"user_id": ME, "username": "owner", "scp": "tweet.read users.read"}
    res = poll_account_alerts(api, store, record)
    assert res["new_count"] == 2  # mentions still work
    joined = " ".join(res["notes"])
    assert "follows.read" in joined and "like.read" in joined


def test_alerts_mcp_dashboard_and_sweep(x_client, rich_x) -> None:
    connect(x_client)
    # Sweep cron triggers alert polling
    sweep = x_client.get(
        "/internal/sweep",
        headers={"authorization": "Bearer super-secret-cron-token-1234"},
    )
    assert sweep.status_code == 200
    body = call(x_client, "twitter_list_alerts")["structuredContent"]
    assert body["unread_count"] == 2
    assert len(body["alerts"]) == 2

    page = x_client.get("/x/alerts").text
    assert "replied to you" in page
    token = csrf(x_client, "/x/alerts")
    r = x_client.post("/x/alerts/read", data={"csrf": token}, follow_redirects=False)
    assert r.status_code == 303
    assert call(x_client, "twitter_list_alerts")["structuredContent"]["unread_count"] == 0


# ---- 3. Account checkup score tests -------------------------------------------------


def test_account_checkup_scoring_is_transparent_and_differentiates_accounts() -> None:
    now = datetime.now(UTC)
    strong_profile = {
        "username": "builder",
        "name": "Builder",
        "description": "Shipping open-source developer tools and writing weekly technical notes.",
        "location": "NYC",
        "url": "https://builder.example",
        "profile_image_url": "https://pbs.twimg.com/profile_images/1/pic.jpg",
        "profile_banner_url": "https://pbs.twimg.com/profile_banners/1/banner",
        "protected": False,
        "public_metrics": {"followers_count": 1000, "following_count": 300, "tweet_count": 500},
    }
    strong_posts = [
        {
            "id": str(i),
            "text": (
                "@alice Great point on OAuth 2.0 PKCE!"
                if i % 3 == 0
                else (
                    f"Detailed technical post #{i} explaining how we built safe "
                    "MCP guardrails for AI agents."
                )
            ),
            "created_at": (now - timedelta(days=i)).isoformat().replace("+00:00", "Z"),
            "referenced_tweets": [{"type": "replied_to", "id": "99"}] if i % 3 == 0 else [],
            "public_metrics": {
                "like_count": 30,
                "reply_count": 4,
                "retweet_count": 3,
                "quote_count": 1,
            },
        }
        for i in range(1, 16)
    ]
    strong = compute_checkup(strong_profile, strong_posts, now=now)
    assert strong["score"] >= 85 and strong["grade"] == "A"
    assert sum(d["score"] for d in strong["breakdown"]) == strong["score"]
    assert sum(d["max_score"] for d in strong["breakdown"]) == 100

    weak_profile = {
        "username": "quiet",
        "description": "",
        "protected": True,
        "public_metrics": {"followers_count": 500, "following_count": 50},
    }
    weak = compute_checkup(weak_profile, [], now=now)
    assert weak["score"] < 30 and weak["grade"] == "F"
    assert len(weak["suggestions"]) >= 3


def test_account_checkup_mcp_and_dashboard(x_client) -> None:
    connect(x_client)
    res = call(x_client, "twitter_account_checkup")["structuredContent"]
    assert 0 <= res["score"] <= 100
    assert len(res["breakdown"]) == 5
    page = x_client.get("/x/checkup").text
    assert "Transparent score breakdown" in page and "@owner" in page


# ---- 4. Feed auto-poster tests ------------------------------------------------------


def test_rss_atom_github_parsing_and_template_rendering() -> None:
    rss = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Blog</title>
      <item>
        <title>Hello RSS</title>
        <link>https://example.com/posts/1</link>
        <guid>post-1</guid>
        <description>First post summary</description>
      </item>
    </channel></rss>"""
    rss_items = parse_rss_or_atom(rss)
    assert len(rss_items) == 1 and rss_items[0].item_id == "post-1"

    atom = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>urn:uuid:atom-1</id>
        <title>Hello Atom</title>
        <link href="https://example.com/atom/1" rel="alternate"/>
        <summary>Atom summary</summary>
      </entry>
    </feed>"""
    atom_items = parse_rss_or_atom(atom)
    assert len(atom_items) == 1 and atom_items[0].link == "https://example.com/atom/1"

    gh = parse_github_releases(
        [
            {
                "id": 10,
                "tag_name": "v1.0.0",
                "name": "v1.0.0",
                "html_url": "https://github.com/a/b/releases/tag/v1.0.0",
                "body": "Notes",
                "draft": False,
            },
            {"id": 11, "tag_name": "v1.1.0-draft", "draft": True},
        ],
        "a/b",
    )
    assert len(gh) == 1 and gh[0].tag == "v1.0.0"

    # Safe template rendering (no str.format traversal, truncates to <= 280 chars)
    long_item = FeedItem(
        item_id="1",
        title="A" * 300,
        link="https://example.com/x",
        tag="v2.0",
        repo="a/b",
    )
    rendered = render_template("Release {tag}: {title} {link}", long_item, "Src")
    assert len(rendered) <= 280 and rendered.endswith("https://example.com/x")
    assert normalize_github_repo("https://github.com/parthit/botrbac") == "parthit/botrbac"


def test_feed_dedupe_and_auto_approve_opt_in() -> None:
    store = MemoryStore()
    feeds = FeedStore(store)
    drafts = DraftQueue(store)

    src = feeds.add(
        kind=FEED_GITHUB,
        target="parthit/botrbac",
        template="Released {tag}: {title} {link}",
        auto_approve=False,
    )
    items = [
        FeedItem(
            item_id="gh:parthit/botrbac:1",
            title="v1.0",
            link="https://github.com/parthit/botrbac/releases/tag/v1.0",
            tag="v1.0",
            repo="parthit/botrbac",
        )
    ]

    r1 = poll_feeds(feeds, drafts, fetcher=lambda _s: items)
    assert r1 == {"drafted": 1, "published": 0, "errors": []}
    assert drafts.pending_count() == 1

    # Second poll with same item must dedupe (0 new drafts).
    r2 = poll_feeds(feeds, drafts, fetcher=lambda _s: items)
    assert r2 == {"drafted": 0, "published": 0, "errors": []}
    assert drafts.pending_count() == 1

    # Explicit opt-in auto-approve publishes directly.
    src_auto = feeds.add(
        kind=FEED_RSS,
        target="https://example.com/feed.xml",
        template="{title} {link}",
        auto_approve=True,
        check_dns=False,
    )
    published_texts: list[str] = []
    r3 = poll_feeds(
        feeds,
        drafts,
        fetcher=lambda s: (
            [FeedItem(item_id="rss-1", title="Auto item", link="https://example.com/1")]
            if s.id == src_auto.id
            else items
        ),
        auto_publish=lambda text: (
            published_texts.append(text) or {"id": "777", "url": "https://x.com/o/status/777"}
        ),
    )
    assert r3["published"] == 1 and published_texts == ["Auto item https://example.com/1"]
    assert src.auto_approve is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/feed.xml",
        "http://localhost:8000/feed.xml",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "file:///etc/passwd",
    ],
)
def test_feed_ssrf_guard_blocks_private_urls(bad_url: str) -> None:
    ok, _ = is_safe_public_url(bad_url)
    assert ok is False


def test_feeds_dashboard_and_mcp(x_client) -> None:
    connect(x_client)
    token = csrf(x_client, "/x/feeds")
    r = x_client.post(
        "/x/feeds/add",
        data={
            "csrf": token,
            "kind": "github_releases",
            "target": "parthit/botrbac",
            "name": "Bot RBAC Releases",
            "template": "New {tag}: {title} {link}",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    listed = call(x_client, "twitter_list_feeds")["structuredContent"]
    assert listed["count"] == 1 and listed["feeds"][0]["auto_approve"] is False
    fid = listed["feeds"][0]["id"]

    # Toggle auto_approve on, then delete
    x_client.post(
        f"/x/feeds/{fid}/toggle",
        data={"csrf": token, "field": "auto_approve"},
        follow_redirects=False,
    )
    assert (
        call(x_client, "twitter_list_feeds")["structuredContent"]["feeds"][0]["auto_approve"]
        is True
    )
    x_client.post(f"/x/feeds/{fid}/delete", data={"csrf": token}, follow_redirects=False)
    assert call(x_client, "twitter_list_feeds")["structuredContent"]["count"] == 0


# ---- 5. Link / phishing safety check tests ------------------------------------------


def test_link_safety_heuristics_and_safe_browsing() -> None:
    # Safe link
    safe = check_link("https://docs.x.com/x-api/introduction", expand=False)
    assert safe["verdict"] == VERDICT_SAFE and safe["risk_score"] == 0

    # Punycode / IDN homograph
    puny = check_link("https://xn--pypal-4ve.com/login", expand=False)
    assert puny["verdict"] == VERDICT_DANGEROUS
    assert any("punycode" in r.lower() for r in puny["reasons"])

    # Brand lookalike / typosquat
    typo = check_link("https://paypa1.com/signin", expand=False)
    assert typo["verdict"] == VERDICT_DANGEROUS
    assert any("typosquat" in r.lower() for r in typo["reasons"])

    # Brand embedded in unrelated domain + suspicious TLD + lure keyword
    lure = check_link("https://twitter-verify.xyz/claim-airdrop", expand=False)
    assert lure["verdict"] == VERDICT_DANGEROUS

    # '@' userinfo phishing trick
    at_trick = check_link("https://x.com@evil.example/login", expand=False)
    assert at_trick["verdict"] == VERDICT_DANGEROUS
    assert any("@" in r for r in at_trick["reasons"])

    # Raw private IP
    priv = check_link("http://169.254.169.254/latest/meta-data/", expand=False)
    assert priv["verdict"] == VERDICT_DANGEROUS

    # Unresolved shortener -> caution
    short = check_link("https://bit.ly/abc123", expand=False)
    assert short["verdict"] == VERDICT_CAUTION

    # Redirect expansion detecting phishing destination
    redir = check_link(
        "https://t.co/xyz",
        redirect_expander=lambda u: ([u, "https://coinbase-verify.xyz/login"], []),
    )
    assert redir["verdict"] == VERDICT_DANGEROUS
    assert redir["final_url"] == "https://coinbase-verify.xyz/login"

    # Google Safe Browsing match escalates even an otherwise clean URL to dangerous
    sb = check_link(
        "https://clean-looking.example/page",
        expand=False,
        safe_browsing_key="fake-key",
        safe_browsing_fn=lambda urls, key: ["Google Safe Browsing flagged SOCIAL_ENGINEERING."],
    )
    assert sb["verdict"] == VERDICT_DANGEROUS and sb["safe_browsing_checked"] is True


def test_post_link_extraction_and_mcp_tool(x_client) -> None:
    connect(x_client)
    allow(x_client, "@bob")
    urls = extract_urls("Visit https://docs.x.com/ and https://paypa1.com/login!")
    assert urls == ["https://docs.x.com/", "https://paypa1.com/login"]

    post_res = check_post_links(
        "Check https://docs.x.com/ and https://paypa1.com/login",
        expand=False,
    )
    assert post_res["overall_verdict"] == VERDICT_DANGEROUS
    assert post_res["links_checked"] == 2

    # MCP tool works on standalone URL
    res = call(
        x_client,
        "twitter_check_links",
        url="https://xn--pypal-4ve.com/login",
    )["structuredContent"]
    assert res["verdict"] == VERDICT_DANGEROUS


# ---- 6. Sample/demo mode & named-role isolation -------------------------------------


@pytest.mark.parametrize("path", ["/x", "/x/alerts", "/x/checkup", "/x/feeds", "/x/links"])
def test_demo_mode_renders_all_x_pages_without_credentials(x_client, path: str) -> None:
    # X is NOT connected here; ?demo=1 must render 200 with a clear sample-data banner.
    r = x_client.get(f"{path}?demo=1")
    assert r.status_code == 200
    assert "Sample data — preview mode" in r.text


def test_named_roles_do_not_get_new_x_tools() -> None:
    assert not (TWITTER_TOOLS & AGENT_ROLE_TOOLS)
