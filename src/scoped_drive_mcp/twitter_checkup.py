"""Transparent 0-100 Account Checkup Score for X (Twitter).

Computes a clear, explainable score across five weighted dimensions using the
authenticated account's profile (`GET /2/users/me`) and recent posts
(`GET /2/users/{id}/tweets`), together with concrete suggestions for every area
that lost points.
"""

from datetime import UTC, datetime
from typing import Any

from .twitter_client import post_text


def _parse_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_reply(post: dict[str, Any]) -> bool:
    refs = post.get("referenced_tweets")
    if isinstance(refs, list) and any(
        isinstance(r, dict) and r.get("type") == "replied_to" for r in refs
    ):
        return True
    return str(post.get("text") or "").lstrip().startswith("@")


def _is_repost(post: dict[str, Any]) -> bool:
    refs = post.get("referenced_tweets")
    return isinstance(refs, list) and any(
        isinstance(r, dict) and r.get("type") == "retweeted" for r in refs
    )


def _grade(score: int) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    if score >= 40:
        return "D"
    return "F"


def compute_checkup(
    profile: dict[str, Any],
    posts: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute a transparent 0-100 account checkup from X profile + recent posts."""
    now_dt = now or datetime.now(UTC)
    metrics = profile.get("public_metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    followers = int(metrics.get("followers_count") or 0)
    following = int(metrics.get("following_count") or 0)
    total_posts_count = int(metrics.get("tweet_count") or len(posts))

    suggestions: list[dict[str, str]] = []
    breakdown: list[dict[str, Any]] = []

    # ---- 1. Profile completeness (25 pts) -----------------------------------------
    bio = str(profile.get("description") or "").strip()
    has_avatar = bool(profile.get("profile_image_url")) and "default_profile" not in str(
        profile.get("profile_image_url") or ""
    )
    has_banner = bool(profile.get("profile_banner_url"))
    has_url = bool(str(profile.get("url") or "").strip())
    has_location = bool(str(profile.get("location") or "").strip())

    profile_pts = 0
    missing_profile: list[str] = []
    if len(bio) >= 40:
        profile_pts += 10
    elif bio:
        profile_pts += 5
        missing_profile.append("expand bio (40+ chars)")
    else:
        missing_profile.append("add a bio")
    if has_avatar:
        profile_pts += 5
    else:
        missing_profile.append("upload a custom profile photo")
    if has_banner:
        profile_pts += 4
    else:
        missing_profile.append("add a header banner")
    if has_url:
        profile_pts += 3
    else:
        missing_profile.append("add a website link")
    if has_location:
        profile_pts += 3
    else:
        missing_profile.append("set a location")

    breakdown.append(
        {
            "key": "profile",
            "label": "Profile completeness",
            "score": profile_pts,
            "max_score": 25,
            "metric": f"{profile_pts}/25 fields complete",
            "detail": (
                "Bio, avatar, banner, URL and location are all set."
                if not missing_profile
                else "Missing: " + ", ".join(missing_profile) + "."
            ),
        }
    )
    if missing_profile:
        suggestions.append(
            {
                "priority": "high" if profile_pts < 15 else "medium",
                "area": "Profile completeness",
                "suggestion": (
                    "Complete your profile: " + ", ".join(missing_profile) + ". "
                    "Visitors decide whether to follow in seconds."
                ),
            }
        )

    # ---- 2. Posting cadence (25 pts) ----------------------------------------------
    timestamps = [
        dt for p in posts if isinstance(p, dict) and (dt := _parse_iso(p.get("created_at")))
    ]
    timestamps.sort(reverse=True)
    posts_last_30d = sum(1 for dt in timestamps if (now_dt - dt).total_seconds() <= 30 * 86400)
    posts_per_week = round(posts_last_30d / (30.0 / 7.0), 2)
    days_since_last = (
        round((now_dt - timestamps[0]).total_seconds() / 86400.0, 1) if timestamps else None
    )

    if posts_per_week >= 3.0 and posts_per_week <= 21.0:
        cadence_pts = 20
    elif posts_per_week >= 1.0:
        cadence_pts = 13
    elif posts_per_week > 21.0:
        cadence_pts = 16
    elif posts_last_30d > 0:
        cadence_pts = 7
    else:
        cadence_pts = 0

    if days_since_last is not None and days_since_last <= 3.0:
        cadence_pts += 5
    elif days_since_last is not None and days_since_last <= 7.0:
        cadence_pts += 3
    elif days_since_last is not None and days_since_last <= 14.0:
        cadence_pts += 1

    cadence_pts = min(25, cadence_pts)
    breakdown.append(
        {
            "key": "cadence",
            "label": "Posting cadence",
            "score": cadence_pts,
            "max_score": 25,
            "metric": f"{posts_per_week:.1f} posts/week",
            "detail": (
                f"{posts_last_30d} posts in the last 30 days"
                + (
                    f" (latest {days_since_last:.0f}d ago)."
                    if days_since_last is not None
                    else " (no recent timestamps)."
                )
            ),
        }
    )
    if posts_per_week < 3.0:
        suggestions.append(
            {
                "priority": "high" if posts_per_week < 1.0 else "medium",
                "area": "Posting cadence",
                "suggestion": (
                    f"You averaged {posts_per_week:.1f} posts/week over the last 30 days. "
                    "Aim for 3–7 posts/week (or connect an RSS/GitHub feed to draft updates)."
                ),
            }
        )
    elif days_since_last is not None and days_since_last > 7.0:
        suggestions.append(
            {
                "priority": "medium",
                "area": "Posting cadence",
                "suggestion": (
                    f"Your latest post was {days_since_last:.0f} days ago. "
                    "Queue a fresh draft to keep your timeline active."
                ),
            }
        )

    # ---- 3. Engagement rate (25 pts) ----------------------------------------------
    original_posts = [p for p in posts if isinstance(p, dict) and not _is_repost(p)]
    engagements: list[int] = []
    for p in original_posts:
        pm = p.get("public_metrics") if isinstance(p.get("public_metrics"), dict) else {}
        likes = int(pm.get("like_count") or 0)
        replies = int(pm.get("reply_count") or 0)
        reposts = int(pm.get("retweet_count") or 0)
        quotes = int(pm.get("quote_count") or 0)
        engagements.append(likes + 2 * replies + 2 * reposts + 2 * quotes)

    avg_weighted_eng = (sum(engagements) / len(engagements)) if engagements else 0.0
    if followers > 0:
        eng_rate_pct = round((avg_weighted_eng / followers) * 100.0, 2)
    else:
        eng_rate_pct = round(avg_weighted_eng, 2)

    if not original_posts:
        eng_pts = 0
    elif followers > 0:
        if eng_rate_pct >= 3.0:
            eng_pts = 25
        elif eng_rate_pct >= 1.5:
            eng_pts = 20
        elif eng_rate_pct >= 0.75:
            eng_pts = 15
        elif eng_rate_pct >= 0.25:
            eng_pts = 10
        else:
            eng_pts = 5
    else:
        # Small/new account without follower metric: score by absolute interactions.
        eng_pts = min(25, int(avg_weighted_eng * 5))

    breakdown.append(
        {
            "key": "engagement",
            "label": "Engagement rate",
            "score": eng_pts,
            "max_score": 25,
            "metric": (
                f"{eng_rate_pct:.2f}% per post"
                if followers > 0
                else f"{avg_weighted_eng:.1f} avg interactions"
            ),
            "detail": (
                f"Weighted score (likes + 2×replies + 2×reposts + 2×quotes) across "
                f"{len(original_posts)} original posts."
            ),
        }
    )
    if eng_pts < 18:
        suggestions.append(
            {
                "priority": "high" if eng_pts < 10 else "medium",
                "area": "Engagement rate",
                "suggestion": (
                    "Boost engagement by ending posts with a concrete question, sharing visual "
                    "takeaways, and replying quickly to early comments."
                ),
            }
        )

    # ---- 4. Conversation / reply ratio (15 pts) -----------------------------------
    reply_count = sum(1 for p in original_posts if _is_reply(p))
    reply_ratio = (reply_count / len(original_posts)) if original_posts else 0.0
    reply_pct = round(reply_ratio * 100.0, 1)

    if not original_posts:
        reply_pts = 0
    elif 0.15 <= reply_ratio <= 0.60:
        reply_pts = 15
    elif 0.05 <= reply_ratio < 0.15 or 0.60 < reply_ratio <= 0.80:
        reply_pts = 10
    else:
        reply_pts = 5

    breakdown.append(
        {
            "key": "conversation",
            "label": "Conversation & reply ratio",
            "score": reply_pts,
            "max_score": 15,
            "metric": f"{reply_pct:.0f}% replies",
            "detail": (
                f"{reply_count} replies out of {len(original_posts)} recent posts "
                "(healthy target: 15%–60%)."
            ),
        }
    )
    if original_posts and reply_ratio < 0.15:
        suggestions.append(
            {
                "priority": "medium",
                "area": "Conversation & reply ratio",
                "suggestion": (
                    f"Only {reply_pct:.0f}% of your recent posts are replies. "
                    "Joining conversations in your niche brings more visits than broadcasting."
                ),
            }
        )
    elif original_posts and reply_ratio > 0.65:
        suggestions.append(
            {
                "priority": "low",
                "area": "Conversation & reply ratio",
                "suggestion": (
                    f"{reply_pct:.0f}% of your recent posts are replies. "
                    "Mix in more standalone original posts so new visitors see your core ideas."
                ),
            }
        )

    # ---- 5. Content richness & reachability (10 pts) ------------------------------
    lengths = [len(post_text(p).strip()) for p in original_posts]
    avg_len = round(sum(lengths) / len(lengths), 1) if lengths else 0.0
    is_protected = bool(profile.get("protected"))

    rich_pts = 0
    if original_posts:
        if avg_len >= 80:
            rich_pts += 6
        elif avg_len >= 40:
            rich_pts += 4
        else:
            rich_pts += 2
    if not is_protected:
        rich_pts += 4
    else:
        suggestions.append(
            {
                "priority": "low",
                "area": "Content & visibility",
                "suggestion": (
                    "Your account is currently protected (private). That limits discovery "
                    "and prevents others from reposting your updates."
                ),
            }
        )
    if original_posts and avg_len < 60:
        suggestions.append(
            {
                "priority": "low",
                "area": "Content & visibility",
                "suggestion": (
                    f"Average post length is {avg_len:.0f} characters. "
                    "Adding brief context or a concrete takeaway helps posts perform better."
                ),
            }
        )

    breakdown.append(
        {
            "key": "content",
            "label": "Content richness & visibility",
            "score": rich_pts,
            "max_score": 10,
            "metric": f"{avg_len:.0f} avg chars",
            "detail": (
                f"Average length {avg_len:.0f} chars; account is "
                + ("protected." if is_protected else "public.")
            ),
        }
    )

    total = sum(item["score"] for item in breakdown)
    return {
        "score": total,
        "max_score": 100,
        "grade": _grade(total),
        "account": f"@{profile.get('username')}" if profile.get("username") else None,
        "name": profile.get("name"),
        "breakdown": breakdown,
        "suggestions": suggestions,
        "stats": {
            "followers": followers,
            "following": following,
            "total_posts": total_posts_count,
            "posts_analyzed": len(posts),
            "original_posts_analyzed": len(original_posts),
            "posts_per_week": posts_per_week,
            "avg_engagement_rate_pct": eng_rate_pct,
            "reply_ratio_pct": reply_pct,
            "avg_post_chars": avg_len,
        },
        "methodology": (
            "Transparent 100-point rubric: Profile completeness (25), Posting cadence (25), "
            "Engagement rate (25), Conversation/reply ratio (15), Content richness (10)."
        ),
    }
