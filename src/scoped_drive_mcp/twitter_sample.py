"""Deterministic sample/demo data for the X (Twitter) dashboard pages.

Used when `?demo=1` is passed (or `TWITTER_DEMO_MODE=1` when X is not connected) so
anyone can preview — and screenshot — every X dashboard page without live X credentials.
Every page using this module displays an unmistakable sample-data banner.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from .twitter_alerts import ALERT_FOLLOW, ALERT_LIKE, ALERT_MENTION, ALERT_REPLY, TwitterAlert
from .twitter_checkup import compute_checkup
from .twitter_drafts import DRAFT_DISCARDED, DRAFT_PENDING, DRAFT_PUBLISHED, TwitterDraft
from .twitter_feeds import FEED_GITHUB, FEED_RSS, FeedSource

SAMPLE_ACCOUNT = "acme_dev"


def sample_drafts() -> tuple[list[TwitterDraft], list[TwitterDraft]]:
    """Return (pending_drafts, history_drafts) for sample mode."""
    now = datetime.now(UTC)
    pending = [
        TwitterDraft(
            id="dr_sample_1",
            text=(
                "Shipping v0.8 of Bot RBAC today: every assistant post now lands in a "
                "draft approval queue before anything goes live on X. https://botrbac.com"
            ),
            reply_to=None,
            status=DRAFT_PENDING,
            created_at=(now - timedelta(minutes=18)).isoformat().replace("+00:00", "Z"),
            created_by="Claude",
            source="assistant",
        ),
        TwitterDraft(
            id="dr_sample_2",
            text=(
                "Thanks for trying it out! You can turn on per-source auto-approve on "
                "X → Feeds, or keep everything in the draft queue by default."
            ),
            reply_to="1899123456789012345",
            status=DRAFT_PENDING,
            created_at=(now - timedelta(hours=1, minutes=12)).isoformat().replace("+00:00", "Z"),
            created_by="Cursor",
            source="assistant",
        ),
        TwitterDraft(
            id="dr_sample_3",
            text="New release v1.4.0: Fast OAuth 2.0 PKCE refresh & RSS auto-drafting https://github.com/parthit/botrbac/releases/tag/v1.4.0",
            reply_to=None,
            status=DRAFT_PENDING,
            created_at=(now - timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
            created_by="feed:GitHub: parthit/botrbac",
            source="feed",
        ),
    ]
    history = [
        TwitterDraft(
            id="dr_sample_4",
            text="Weekend project: wired up live mention + follower alerts via X API v2.",
            reply_to=None,
            status=DRAFT_PUBLISHED,
            created_at=(now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
            created_by="You (dashboard)",
            source="dashboard",
            published_at=(now - timedelta(days=1, hours=-1)).isoformat().replace("+00:00", "Z"),
            post_id="1898888777666555444",
            post_url="https://x.com/acme_dev/status/1898888777666555444",
        ),
        TwitterDraft(
            id="dr_sample_5",
            text="Hot take: tabs vs spaces? (discarded draft)",
            reply_to=None,
            status=DRAFT_DISCARDED,
            created_at=(now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            created_by="Grok",
            source="assistant",
        ),
    ]
    return pending, history


def sample_alerts() -> list[TwitterAlert]:
    now = datetime.now(UTC)
    return [
        TwitterAlert(
            id="al_sample_1",
            kind=ALERT_REPLY,
            created_at=(now - timedelta(minutes=14)).isoformat().replace("+00:00", "Z"),
            actor_id="201",
            actor_username="dev_maya",
            actor_name="Maya Lin",
            summary="@dev_maya replied to you",
            post_id="1899123456789012345",
            post_url="https://x.com/dev_maya/status/1899123456789012345",
            text="Love the draft approval queue! Does it also support GitHub release feeds?",
            read=False,
        ),
        TwitterAlert(
            id="al_sample_2",
            kind=ALERT_FOLLOW,
            created_at=(now - timedelta(minutes=47)).isoformat().replace("+00:00", "Z"),
            actor_id="202",
            actor_username="infra_sam",
            actor_name="Sam Rivera",
            summary="@infra_sam followed you",
            read=False,
        ),
        TwitterAlert(
            id="al_sample_3",
            kind=ALERT_LIKE,
            created_at=(now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
            actor_id="203",
            actor_username="sec_alex",
            actor_name="Alex Chen",
            summary="@sec_alex liked your post",
            post_id="1898888777666555444",
            post_url="https://x.com/acme_dev/status/1898888777666555444",
            text="Weekend project: wired up live mention + follower alerts via X API v2.",
            read=False,
        ),
        TwitterAlert(
            id="al_sample_4",
            kind=ALERT_MENTION,
            created_at=(now - timedelta(hours=6)).isoformat().replace("+00:00", "Z"),
            actor_id="204",
            actor_username="oss_weekly",
            actor_name="OSS Weekly",
            summary="@oss_weekly mentioned you",
            post_id="1898777666555444333",
            post_url="https://x.com/oss_weekly/status/1898777666555444333",
            text="Featured @acme_dev in this week's MCP security roundup!",
            read=True,
        ),
    ]


def sample_checkup() -> dict[str, Any]:
    now = datetime.now(UTC)
    profile = {
        "id": "100",
        "username": SAMPLE_ACCOUNT,
        "name": "Acme Dev",
        "description": "Building open-source MCP guardrails and developer tools.",
        "location": "San Francisco, CA",
        "url": "https://botrbac.com",
        "profile_image_url": "https://pbs.twimg.com/profile_images/100/avatar.jpg",
        "profile_banner_url": "",  # Missing banner so a concrete suggestion appears
        "protected": False,
        "public_metrics": {
            "followers_count": 1420,
            "following_count": 310,
            "tweet_count": 412,
        },
    }
    posts = [
        {
            "id": "10",
            "text": (
                "Draft-then-approve posting keeps AI assistants helpful without risking "
                "accidental tweets. How do you review bot drafts?"
            ),
            "created_at": (now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 34,
                "reply_count": 6,
                "retweet_count": 5,
                "quote_count": 2,
            },
        },
        {
            "id": "11",
            "text": (
                "@dev_maya Yes! RSS/Atom feeds and GitHub releases both land in the "
                "approval queue."
            ),
            "created_at": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "referenced_tweets": [{"type": "replied_to", "id": "99"}],
            "public_metrics": {
                "like_count": 8,
                "reply_count": 2,
                "retweet_count": 0,
                "quote_count": 0,
            },
        },
        {
            "id": "12",
            "text": (
                "Added punycode and lookalike domain detection to our link safety checker "
                "before any post goes out."
            ),
            "created_at": (now - timedelta(days=5)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 21,
                "reply_count": 3,
                "retweet_count": 4,
                "quote_count": 1,
            },
        },
        {
            "id": "13",
            "text": (
                "Migrated our X integration to OAuth 2.0 PKCE S256 with minimal scopes "
                "ahead of the OAuth 1.0a retirement."
            ),
            "created_at": (now - timedelta(days=9)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 19,
                "reply_count": 4,
                "retweet_count": 3,
                "quote_count": 0,
            },
        },
        {
            "id": "14",
            "text": (
                "Quick release note: Postgres and Upstash Redis stores now share the "
                "exact same signed record format."
            ),
            "created_at": (now - timedelta(days=14)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 14,
                "reply_count": 1,
                "retweet_count": 2,
                "quote_count": 0,
            },
        },
        {
            "id": "15",
            "text": "Testing scheduled sweeps on Vercel with CRON_SECRET.",
            "created_at": (now - timedelta(days=20)).isoformat().replace("+00:00", "Z"),
            "public_metrics": {
                "like_count": 9,
                "reply_count": 1,
                "retweet_count": 0,
                "quote_count": 0,
            },
        },
    ]
    result = compute_checkup(profile, posts, now=now)
    result["sample"] = True
    return result


def sample_feeds() -> list[FeedSource]:
    now = datetime.now(UTC)
    return [
        FeedSource(
            id="fd_sample_1",
            name="GitHub: parthit/botrbac",
            kind=FEED_GITHUB,
            target="parthit/botrbac",
            template="New release {tag}: {title} {link}",
            auto_approve=False,
            enabled=True,
            created_at=(now - timedelta(days=7)).isoformat().replace("+00:00", "Z"),
            last_checked_at=(now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        ),
        FeedSource(
            id="fd_sample_2",
            name="Engineering Blog RSS",
            kind=FEED_RSS,
            target="https://botrbac.com/changelog.xml",
            template="Fresh post from {source}: {title} — {link}",
            auto_approve=False,
            enabled=True,
            created_at=(now - timedelta(days=14)).isoformat().replace("+00:00", "Z"),
            last_checked_at=(now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        ),
    ]


def sample_link_checks() -> list[dict[str, Any]]:
    return [
        {
            "url": "https://docs.x.com/x-api/introduction",
            "final_url": "https://docs.x.com/x-api/introduction",
            "verdict": "safe",
            "risk_score": 0,
            "reasons": ["No phishing, homograph, or suspicious redirect indicators found."],
            "redirect_chain": ["https://docs.x.com/x-api/introduction"],
            "safe_browsing_checked": False,
        },
        {
            "url": "https://bit.ly/3example",
            "final_url": "https://bit.ly/3example",
            "verdict": "caution",
            "risk_score": 30,
            "reasons": [
                "Could not reach URL to expand redirects.",
                "Shortened link (bit.ly) whose final destination could not be verified.",
            ],
            "redirect_chain": ["https://bit.ly/3example"],
            "safe_browsing_checked": False,
        },
        {
            "url": "https://xn--pypal-4ve.com/login-verify",
            "final_url": "https://xn--pypal-4ve.com/login-verify",
            "verdict": "dangerous",
            "risk_score": 100,
            "reasons": [
                (
                    "Domain uses punycode/IDN (xn--pypal-4ve.com -> pаypal.com), "
                    "often abused in homograph phishing."
                ),
                "Domain 'xn--pypal-4ve.com' looks like a typosquat of paypal.com.",
            ],
            "redirect_chain": ["https://xn--pypal-4ve.com/login-verify"],
            "safe_browsing_checked": False,
        },
    ]
