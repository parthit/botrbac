"""Link and phishing safety checker for X (Twitter) posts and standalone URLs.

Given a URL or post text, extracts links, safely expands redirects hop-by-hop with strict
timeouts and SSRF checks, inspects domains for punycode/IDN homographs, brand lookalikes,
and known-bad phishing patterns, and optionally consults the Google Safe Browsing v4 API
when `GOOGLE_SAFE_BROWSING_API_KEY` is configured.
"""

import ipaddress
import re
import unicodedata
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .twitter_feeds import is_safe_public_url

VERDICT_SAFE = "safe"
VERDICT_CAUTION = "caution"
VERDICT_DANGEROUS = "dangerous"

MAX_HOPS = 5
MAX_URLS_PER_POST = 10
DEFAULT_TIMEOUT = 5.0

_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.IGNORECASE)

# Common URL shorteners: not inherently malicious, but hide the destination.
SHORTENER_HOSTS: frozenset[str] = frozenset(
    {
        "t.co",
        "bit.ly",
        "tinyurl.com",
        "goo.gl",
        "ow.ly",
        "is.gd",
        "buff.ly",
        "rb.gy",
        "cutt.ly",
        "shorturl.at",
        "rebrand.ly",
        "tiny.cc",
    }
)

# High-value brands frequently targeted by lookalike / typosquat phishing links on X.
PROTECTED_DOMAINS: tuple[str, ...] = (
    "x.com",
    "twitter.com",
    "google.com",
    "github.com",
    "apple.com",
    "microsoft.com",
    "paypal.com",
    "coinbase.com",
    "binance.com",
    "metamask.io",
    "stripe.com",
    "amazon.com",
    "discord.com",
    "openai.com",
    "anthropic.com",
)

# TLDs disproportionately abused in credential/airdrop phishing when paired with lure keywords.
SUSPICIOUS_TLDS: frozenset[str] = frozenset(
    {"zip", "mov", "top", "xyz", "click", "gq", "ml", "tk", "cf", "ga", "work", "loan", "cam"}
)

PHISHING_KEYWORDS: tuple[str, ...] = (
    "login",
    "signin",
    "sign-in",
    "verify",
    "verification",
    "airdrop",
    "claim",
    "wallet",
    "seedphrase",
    "recover",
    "suspend",
    "security-alert",
    "confirm-account",
    "oauth",
)

SAFE_BROWSING_URL = "https://safebrowsing.googleapis.com/v4/threatMatches:find"


def extract_urls(text: str) -> list[str]:
    """Extract unique http(s) URLs from post text, stripping trailing punctuation."""
    seen: set[str] = set()
    out: list[str] = []
    for match in _URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,;:!?\"'")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
            if len(out) >= MAX_URLS_PER_POST:
                break
    return out


def _registrable_domain(host: str) -> str:
    parts = [p for p in host.lower().strip(".").split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    # Handle common two-part public suffixes like co.uk / com.au simply.
    if parts[-1] in ("uk", "au", "jp", "nz", "br", "in") and parts[-2] in ("co", "com", "org"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _has_punycode_or_mixed_script(host: str) -> tuple[bool, str | None]:
    labels = [lbl for lbl in host.lower().split(".") if lbl]
    if any(lbl.startswith("xn--") for lbl in labels):
        try:
            decoded = host.encode("ascii").decode("idna")
        except UnicodeError:
            decoded = host
        return (
            True,
            f"Domain uses punycode/IDN ({host} -> {decoded}), often abused in homograph phishing.",
        )
    scripts: set[str] = set()
    for ch in host:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            if "CYRILLIC" in name:
                scripts.add("CYRILLIC")
            elif "GREEK" in name:
                scripts.add("GREEK")
            elif "LATIN" in name:
                scripts.add("LATIN")
    if len(scripts) > 1:
        joined = ", ".join(sorted(scripts))
        return True, f"Domain mixes Unicode scripts ({joined}) — possible homograph attack."
    return False, None


def _lookalike_reason(host: str) -> str | None:
    reg = _registrable_domain(host)
    if reg in PROTECTED_DOMAINS:
        return None
    reg_label = reg.split(".", 1)[0]
    for brand in PROTECTED_DOMAINS:
        brand_label = brand.split(".", 1)[0]
        if len(brand_label) < 4:
            # Avoid false positives on 1-char "x.com" except explicit subdomain/prefix spoofing.
            if brand == "x.com" and (
                host.startswith(("x-com.", "xcom-", "login-x.", "verify-x."))
                or "x-com" in reg_label
            ):
                return f"Domain '{host}' mimics {brand}."
            continue
        # Brand name embedded in an unrelated domain (e.g. paypal-verify.xyz or twitter.evil.com)
        if brand_label in host and reg != brand:
            return f"Domain '{host}' embeds '{brand_label}' but is not {brand}."
        # 1-2 character typosquat of the registrable label (e.g. paypa1.com, githib.com)
        dist = _levenshtein(reg_label, brand_label)
        if 1 <= dist <= (1 if len(brand_label) <= 5 else 2):
            return f"Domain '{reg}' looks like a typosquat of {brand}."
    return None


def _expand_redirects(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_hops: int = MAX_HOPS,
    check_dns: bool = True,
) -> tuple[list[str], list[str]]:
    """Follow redirects hop-by-hop with SSRF checks on every hop.

    Returns (chain_of_urls, warning_notes).
    """
    chain = [url]
    notes: list[str] = []
    current = url
    for _ in range(max_hops):
        if check_dns:
            ok, reason = is_safe_public_url(current)
            if not ok:
                notes.append(f"Blocked redirect target ({reason})")
                break
        try:
            resp = httpx.head(
                current,
                follow_redirects=False,
                timeout=timeout,
                headers={"User-Agent": "BotRBAC-LinkCheck/1.0"},
            )
            if resp.status_code == 405:
                resp = httpx.get(
                    current,
                    follow_redirects=False,
                    timeout=timeout,
                    headers={"User-Agent": "BotRBAC-LinkCheck/1.0"},
                )
        except httpx.HTTPError:
            notes.append("Could not reach URL to expand redirects.")
            break
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = (resp.headers.get("location") or "").strip()
            if not loc:
                break
            nxt = urljoin(current, loc)
            if nxt in chain:
                notes.append("Redirect loop detected.")
                break
            chain.append(nxt)
            current = nxt
            continue
        break
    else:
        notes.append(f"Exceeded {max_hops} redirects.")
    return chain, notes


def _check_google_safe_browsing(
    urls: list[str],
    api_key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[str]:
    """Query Google Safe Browsing v4 Lookup API; returns matched threat descriptions."""
    body = {
        "client": {"clientId": "botrbac", "clientVersion": "1.0"},
        "threatInfo": {
            "threatTypes": [
                "MALWARE",
                "SOCIAL_ENGINEERING",
                "UNWANTED_SOFTWARE",
                "POTENTIALLY_HARMFUL_APPLICATION",
            ],
            "platformTypes": ["ANY_PLATFORM"],
            "threatEntryTypes": ["URL"],
            "threatEntries": [{"url": u} for u in urls],
        },
    }
    try:
        resp = httpx.post(
            SAFE_BROWSING_URL,
            params={"key": api_key},
            json=body,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        return []
    matches = data.get("matches")
    if not isinstance(matches, list):
        return []
    threats: list[str] = []
    for m in matches:
        if isinstance(m, dict) and m.get("threatType"):
            threats.append(f"Google Safe Browsing flagged {m['threatType']}.")
    return threats


def check_link(
    url: str,
    *,
    expand: bool = True,
    safe_browsing_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    redirect_expander: Callable[[str], tuple[list[str], list[str]]] | None = None,
    safe_browsing_fn: Callable[[list[str], str], list[str]] | None = None,
    check_dns: bool = True,
) -> dict[str, Any]:
    """Analyse one URL and return a verdict (`safe`, `caution`, `dangerous`) with reasons."""
    raw = (url or "").strip()
    reasons: list[str] = []
    risk = 0

    try:
        parts = urlsplit(raw)
    except ValueError:
        return {
            "url": raw,
            "final_url": raw,
            "verdict": VERDICT_DANGEROUS,
            "risk_score": 90,
            "reasons": ["Malformed URL."],
            "redirect_chain": [raw],
            "safe_browsing_checked": False,
        }

    if parts.scheme.lower() not in ("http", "https"):
        return {
            "url": raw,
            "final_url": raw,
            "verdict": VERDICT_DANGEROUS,
            "risk_score": 95,
            "reasons": [f"Disallowed or dangerous URL scheme '{parts.scheme or 'missing'}'."],
            "redirect_chain": [raw],
            "safe_browsing_checked": False,
        }

    # Expand redirects safely if requested.
    if redirect_expander is not None:
        chain, expand_notes = redirect_expander(raw)
    elif expand:
        chain, expand_notes = _expand_redirects(raw, timeout=timeout, check_dns=check_dns)
    else:
        chain, expand_notes = [raw], []

    final_url = chain[-1]
    for note in expand_notes:
        reasons.append(note)
        if "Blocked redirect" in note or "loop" in note:
            risk += 50
        else:
            risk += 10

    if len(chain) >= 4:
        reasons.append(f"Long redirect chain ({len(chain)} hops).")
        risk += 15

    # Inspect every URL in the chain (especially initial and final).
    inspected_hosts: set[str] = set()
    for candidate in (raw, final_url):
        cp = urlsplit(candidate)
        host = (cp.hostname or "").lower()
        if not host or host in inspected_hosts:
            continue
        inspected_hosts.add(host)

        # Credential-in-URL phishing trick: https://x.com@evil.example
        if cp.username or cp.password or "@" in cp.netloc:
            reasons.append("URL contains '@' userinfo, a classic phishing obfuscation trick.")
            risk += 60

        # Raw IP literal host
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if not ip.is_global:
                reasons.append(f"URL points to a private/local IP address ({host}).")
                risk += 70
            else:
                reasons.append(f"URL uses a raw IP address ({host}) instead of a domain name.")
                risk += 35

        # Non-standard port
        if cp.port and cp.port not in (80, 443):
            reasons.append(f"Uses non-standard port {cp.port}.")
            risk += 15

        # Punycode / IDN homograph
        puny, puny_reason = _has_punycode_or_mixed_script(host)
        if puny and puny_reason:
            reasons.append(puny_reason)
            risk += 60

        # Brand lookalike / typosquat
        lookalike = _lookalike_reason(host)
        if lookalike:
            reasons.append(lookalike)
            risk += 65

        # Excessive subdomains (e.g. login.x.com.verify.evil.xyz)
        if host.count(".") >= 4 and ip is None:
            reasons.append(f"Excessive subdomain nesting ({host}).")
            risk += 20

        # Suspicious TLD + phishing keywords
        tld = host.rsplit(".", 1)[-1] if "." in host else ""
        lowered_full = f"{host}{cp.path}?{cp.query}".lower()
        hit_kw = [kw for kw in PHISHING_KEYWORDS if kw in lowered_full]
        if tld in SUSPICIOUS_TLDS:
            if hit_kw:
                reasons.append(f"Suspicious TLD '.{tld}' combined with lure keyword '{hit_kw[0]}'.")
                risk += 45
            else:
                reasons.append(f"Uses high-abuse TLD '.{tld}'.")
                risk += 15
        elif cp.scheme == "http" and hit_kw:
            reasons.append(f"Unencrypted HTTP link with sensitive keyword '{hit_kw[0]}'.")
            risk += 30

        # URL shortener that did not resolve to a different final host
        if host in SHORTENER_HOSTS and candidate == final_url:
            reasons.append(
                f"Shortened link ({host}) whose final destination could not be verified."
            )
            risk += 20

    # Optional Google Safe Browsing v4 check
    sb_checked = False
    if safe_browsing_key and safe_browsing_key.strip():
        sb_checked = True
        sb_call = safe_browsing_fn or (
            lambda urls, key: _check_google_safe_browsing(urls, key, timeout=timeout)
        )
        threats = sb_call(list(dict.fromkeys(chain)), safe_browsing_key.strip())
        if threats:
            reasons.extend(threats)
            risk = max(risk, 95)

    risk = min(100, risk)
    if risk >= 60:
        verdict = VERDICT_DANGEROUS
    elif risk >= 20:
        verdict = VERDICT_CAUTION
    else:
        verdict = VERDICT_SAFE

    if not reasons:
        reasons.append("No phishing, homograph, or suspicious redirect indicators found.")

    return {
        "url": raw,
        "final_url": final_url,
        "verdict": verdict,
        "risk_score": risk,
        "reasons": reasons,
        "redirect_chain": chain,
        "safe_browsing_checked": sb_checked,
    }


def check_post_links(
    text: str,
    *,
    expand: bool = True,
    safe_browsing_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    redirect_expander: Callable[[str], tuple[list[str], list[str]]] | None = None,
    safe_browsing_fn: Callable[[list[str], str], list[str]] | None = None,
    check_dns: bool = True,
) -> dict[str, Any]:
    """Extract and check all URLs found in a post."""
    urls = extract_urls(text)
    if not urls:
        return {
            "overall_verdict": VERDICT_SAFE,
            "links_checked": 0,
            "results": [],
            "note": "No links found in the text.",
        }
    results = [
        check_link(
            u,
            expand=expand,
            safe_browsing_key=safe_browsing_key,
            timeout=timeout,
            redirect_expander=redirect_expander,
            safe_browsing_fn=safe_browsing_fn,
            check_dns=check_dns,
        )
        for u in urls
    ]
    verdicts = {r["verdict"] for r in results}
    if VERDICT_DANGEROUS in verdicts:
        overall = VERDICT_DANGEROUS
    elif VERDICT_CAUTION in verdicts:
        overall = VERDICT_CAUTION
    else:
        overall = VERDICT_SAFE
    return {
        "overall_verdict": overall,
        "links_checked": len(results),
        "results": results,
    }
