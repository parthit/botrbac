"""Repository rules that used to be prose in AGENTS.md, CONTRIBUTING.md and the docs.

Each test replaces a sentence an agent or contributor had to read and remember. If one fails,
its message says what to do; there is no other place the rule is written down.
"""

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from botrbac_server.config import Role
from botrbac_server.policy import OPT_IN_TOOLS, ROLE_TOOLS

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "botrbac_server"


def _git_files() -> list[str]:
    git = shutil.which("git")
    if git is None or not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(  # noqa: S603 (fixed argv)
        [git, "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    return out.splitlines()


# --- docs/tools.md restates policy.ROLE_TOOLS: keep the two in step -----------------------------

_ROW = re.compile(r"^\| (?P<tools>.+?) \|(?P<v>[^|]*)\|(?P<e>[^|]*)\|(?P<a>[^|]*)\|\s*$")


def _tools_md_table() -> dict[str, set[str]]:
    by_role: dict[str, set[str]] = {"viewer": set(), "editor": set(), "admin": set()}
    rows = 0
    for line in (REPO / "docs" / "tools.md").read_text().splitlines():
        m = _ROW.match(line)
        if m and m["tools"] == "Tool":
            # The dashboard's words come first, and the columns are read in this order below.
            headers = [m[c].strip() for c in "vea"]
            assert headers == [
                "Read only (`viewer`)",
                "Read and edit (`editor`)",
                "Full (`admin`)",
            ], f"docs/tools.md: name the access levels as the dashboard does, got {headers}"
            rows += 1
        if not m or not m["tools"].startswith("`"):
            continue
        assert rows, "docs/tools.md: a tool table needs its header row"
        # A row names one or more tools as `name(...)`; descriptions in parentheses follow.
        names = re.findall(r"`([a-z_]+)\(", m["tools"])
        for role in by_role:
            if "✓" in m[role[0]]:
                by_role[role].update(names)
    return by_role


@pytest.mark.parametrize("role", list(Role))
def test_tools_md_role_table_matches_policy(role: Role) -> None:
    documented = _tools_md_table()[role.value]
    actual = set(ROLE_TOOLS[role]) | set(OPT_IN_TOOLS.get(role, frozenset()))
    assert documented == actual, (
        f"docs/tools.md role table is out of step with policy.ROLE_TOOLS for {role.value}: "
        f"missing from the doc {sorted(actual - documented)}, "
        f"not in policy {sorted(documented - actual)}"
    )


def test_tools_md_error_codes_exist_in_code() -> None:
    text = (REPO / "docs" / "tools.md").read_text()
    section = text.split("### Error codes", 1)[1].split("\n## ", 1)[0]
    codes = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.M))
    codes |= set(re.findall(r"`([a-z_]+)`", section.split("Other tools add", 1)[-1]))
    codes -= {"error", "message", "retryable", "action"}
    assert codes, "could not find the error-code table in docs/tools.md"
    source = "\n".join(p.read_text() for p in SRC.rglob("*.py"))
    missing = sorted(c for c in codes if f'"{c}"' not in source)
    assert not missing, f"docs/tools.md documents error codes no code emits: {missing}"


# --- Dependencies ----------------------------------------------------------------------------


def test_requirements_txt_matches_uv_lock() -> None:
    """requirements.txt is the deployed set as a flat list: the dependency audit reads it, and
    a host without uv installs from it (Vercel itself uses uv.lock;
    docs/maintainers/releasing.md)."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv not installed")
    exported = subprocess.run(  # noqa: S603 (fixed argv)
        [uv, "export", "--frozen", "--no-dev", "--no-emit-project", "-q"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    if exported.returncode != 0:
        pytest.skip(f"uv export failed: {exported.stderr.strip()[:200]}")

    def body(text: str) -> list[str]:
        return [ln for ln in text.splitlines() if ln and not ln.startswith("#")]

    assert body(exported.stdout) == body((REPO / "requirements.txt").read_text()), (
        "requirements.txt drifted from uv.lock. Run: "
        "uv export --no-dev --no-emit-project -o requirements.txt"
    )


def test_the_sandbox_image_is_pinned_and_gets_every_file_its_build_reads() -> None:
    """vm/Dockerfile.dockerignore once left out hatch_build.py, and the image could not be
    built. The base image is pinned by digest and npm packages by version."""
    dockerfile = (REPO / "vm" / "Dockerfile").read_text()
    allowed = (REPO / "vm" / "Dockerfile.dockerignore").read_text().splitlines()
    for name in ("pyproject.toml", "README.md", "LICENSE", "hatch_build.py", "vm/requirements.txt"):
        assert f"!{name}" in allowed, f"the image's build needs {name}"
    assert re.search(r"^FROM \S+@sha256:[0-9a-f]{64}$", dockerfile, re.M)
    agents = re.findall(r"@[a-z-]+/[a-z-]+(@[\d.]+)?", dockerfile)
    assert agents and all(agents), "pin the agents' npm packages to exact versions"


@pytest.mark.parametrize("path", ["package.json", "tests/browser/package.json"])
def test_node_dependencies_are_pinned_exactly(path: str) -> None:
    pkg = json.loads((REPO / path).read_text())
    loose = {
        name: spec
        for section in ("dependencies", "devDependencies", "overrides")
        for name, spec in pkg.get(section, {}).items()
        if not re.fullmatch(r"\d+\.\d+\.\d+", spec)
    }
    assert not loose, f"pin these to an exact version in {path}: {loose}"


# --- Secrets ---------------------------------------------------------------------------------

_SECRET_FILES = re.compile(
    r"(^|/)(\.env(\..+)?|credentials.*\.json|service-account.*\.json|client_secret.*\.json"
    r"|token.*\.json|.*-sa-key\.json)$"
)


def test_no_secret_files_are_tracked() -> None:
    tracked = [f for f in _git_files() if _SECRET_FILES.search(f) and f != ".env.example"]
    assert not tracked, f"never commit .env, tokens or Google client JSON: {tracked}"


# Keys with a shape of their own. A made-up one in a test must not have the real shape
# (split it, "AKIA" + "...") or say it is made up: test, example, fake, dummy, not-a.
_KEY_SHAPES = re.compile(
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|GOCSPX-[0-9A-Za-z_-]{20,}|gh[pousr]_[0-9A-Za-z]{36}"
    r"|github_pat_[0-9A-Za-z_]{50,}|sk-ant-[0-9A-Za-z_-]{20,}|sk-proj-[0-9A-Za-z_-]{20,}"
    r"|xox[abprs]-[0-9A-Za-z-]{20,}|pypi-AgEI[0-9A-Za-z_-]{20,}|ntn_[0-9A-Za-z]{40,}"
    r"|vercel_blob_rw_[0-9A-Za-z_]{20,}|1//0[0-9A-Za-z_-]{40,}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\s+[A-Za-z0-9+/=]{40}"
)
_MADE_UP = re.compile(r"test|example|fake|dummy|not-?a|xxxx|0000|1234", re.I)


def test_no_key_is_in_a_tracked_file() -> None:
    found = []
    for name in _git_files():
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for m in _KEY_SHAPES.finditer(text):
            if not _MADE_UP.search(m[0]):
                line = text.count("\n", 0, m.start()) + 1
                found.append(f"{name}:{line}: {m[0][:8]}…")
    assert not found, f"looks like a real key; if it is, revoke it, then remove it: {found}"


# --- Architecture: dependencies point away from the composition root ----------------------


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pkg = path.relative_to(SRC.parent).with_suffix("").parts[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg[: len(pkg) - node.level + 1]
                mod = ".".join(base + ((node.module,) if node.module else ()))
                names.add(mod)
                names.update(f"{mod}.{a.name}" for a in node.names)
            elif node.module:
                names.add(node.module)
    return names


def test_nothing_imports_the_composition_root() -> None:
    """server.build_app() wires everything together; nothing below it may import it."""
    offenders = sorted(
        str(p.relative_to(REPO))
        for p in SRC.rglob("*.py")
        if p.name not in ("server.py", "serve.py") and "botrbac_server.server" in _imports(p)
    )
    assert not offenders, (
        "only the two ways in (api/index.py for Vercel, serve.py for `botrbac serve`) and "
        f"tests may import botrbac_server.server: {offenders}"
    )


def test_botrbac_cli_does_not_import_the_server() -> None:
    """The CLI ships on people's computers; the server imports from it, never the reverse."""
    cli = REPO / "src" / "botrbac_cli"
    offenders = sorted(
        str(p.relative_to(REPO))
        for p in cli.rglob("*.py")
        if any(n.startswith("botrbac_server") for n in _imports(p))
    )
    assert not offenders, f"botrbac_cli must not import botrbac_server: {offenders}"
    # The one door: `botrbac serve` loads botrbac_server.serve by name when it runs, so an
    # install without the `server` extra never touches the server package.
    named = {
        str(p.relative_to(cli)): p.read_text().count('"botrbac_server.')
        for p in cli.rglob("*.py")
        if '"botrbac_server.' in p.read_text()
    }
    assert named == {"main.py": 1}, f"only `serve` may load the server, by name: {named}"
    assert '_SERVE_MODULE = "botrbac_server.serve"' in (cli / "main.py").read_text()


# --- scripts/check runs what CI runs ---------------------------------------------------------


def test_check_script_runs_every_ci_command() -> None:
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    job = ci.split("\n  audit:", 1)[0]
    # CI runs the suite in shares, `$(scripts/test-shard 1/3)`; the script runs all of it.
    commands = {
        re.sub(r" \$\(scripts/test-shard .*\)$", "", line.strip().removeprefix("run:").strip())
        for line in job.splitlines()
        if line.strip().startswith(
            ("run: uv run", "run: npm", "uv export", "git diff", "node ", "npm ")
        )
    }
    script = (REPO / "scripts" / "check").read_text()
    missing = sorted(c for c in commands if c not in script)
    assert not missing, f"scripts/check is missing CI steps: {missing}"


def _shard(share: str) -> list[str]:
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(REPO / "scripts" / "test-shard"), share],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.split()


def test_ci_runs_every_test_file_once_on_each_python() -> None:
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    every = sorted(p.relative_to(REPO).as_posix() for p in (REPO / "tests").rglob("test_*.py"))
    for job, after in (("test", "lint"), ("compat", "package")):
        body = ci.split(f"\n  {job}:\n", 1)[1].split(f"\n  {after}:\n", 1)[0]
        total = re.search(r"\$\(scripts/test-shard \$\{\{ matrix\.shard \}\}/(\d+)\)", body)
        assert total, f"ci.yml: {job} runs its share of the tests with scripts/test-shard"
        shards = range(1, int(total[1]) + 1)
        assert f"shard: [{', '.join(map(str, shards))}]\n" in body, f"ci.yml: {job} needs {shards}"
        files = [_shard(f"{n}/{total[1]}") for n in shards]
        assert sorted(sum(files, [])) == every
        # Postgres and Redis run for shard 1 only; without them this file's tests skip.
        assert "tests/test_store_backends.py" in files[0]
        assert body.count("${{ matrix.shard == 1 && '") == 4, "both images and both addresses"


# --- the review bot reads untrusted pull request text -----------------------------------------


def test_review_bot_comments_only_on_its_pull_request_with_inline_text() -> None:
    """Audit 2026-12-11: `Bash(gh pr comment:*)` let an instruction hidden in a diff post any
    file (`--body-file /proc/self/environ`) on any issue or pull request."""
    workflow = (REPO / ".github" / "workflows" / "claude-review.yml").read_text()
    allowed = re.search(r'--allowedTools "([^"]+)"', workflow)
    assert allowed, "claude-review.yml must list the review bot's tools with --allowedTools"
    tools = allowed.group(1).split(",")
    comment = [t for t in tools if "gh pr comment" in t]
    assert comment == ["Bash(gh pr comment ${{ github.event.pull_request.number }} --body *)"], (
        f"the review bot may comment only on its pull request, with --body: {comment}"
    )
    assert not any("body-file" in t or re.search(r"\bgh (?!pr (diff|view):\*)", t)
                   for t in tools if t not in comment), tools  # fmt: skip


# --- relative links in the docs point at files and headings that exist ---------------------------

_DOC_ROOTS = ("README.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md", "llms.txt")
_LINK = re.compile(r"(?<!\!)\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_FENCE = re.compile(r"^(```|~~~)")


def _prose(text: str) -> str:
    """The Markdown without fenced code blocks and inline code, where `[x](y)` is not a link."""
    out, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            out.append(re.sub(r"`[^`\n]*`", "", line))
    return "\n".join(out)


def _anchors(path: Path) -> set[str]:
    """The `#fragment` of each heading, as GitHub makes it (a repeat gets -1, -2, ...)."""
    found: set[str] = set()
    counts: dict[str, int] = {}
    fenced = False
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if _FENCE.match(line.strip()):
            fenced = not fenced
            continue
        m = None if fenced else re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if not m:
            continue
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m[1])  # a link's text only
        title = re.sub(r"[`*]", "", title).strip().lower()
        slug = re.sub(r"[^\w\- ]", "", title).replace(" ", "-")
        n = counts.get(slug, 0)
        counts[slug] = n + 1
        found.add(slug if n == 0 else f"{slug}-{n}")
    found.update(re.findall(r"<a\s+(?:id|name)=\"([^\"]+)\"", text))
    return found


def _doc_files() -> list[Path]:
    docs = sorted((REPO / "docs").rglob("*.md"))
    return [REPO / name for name in _DOC_ROOTS if (REPO / name).exists()] + docs


def test_relative_links_in_the_docs_resolve() -> None:
    """A file that moves, or a heading that is renamed, breaks the links to it. Fix the link
    this names (or the heading), in the same change."""
    broken: list[str] = []
    for doc in _doc_files():
        here = doc.relative_to(REPO)
        for target in _LINK.findall(_prose(doc.read_text())):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("//"):
                continue  # https:, mailto: and the like
            name, _, fragment = target.partition("#")
            name = name.split("?", 1)[0]
            if name.startswith("/"):
                continue  # a path on the site, not in the repository
            dest = doc if not name else (doc.parent / name).resolve()
            if not dest.exists():
                broken.append(f"{here}: ({target}) names a file that does not exist")
            elif fragment and dest.suffix == ".md" and fragment.lower() not in _anchors(dest):
                broken.append(f"{here}: ({target}) names a heading {dest.name} does not have")
    assert not broken, "broken relative links:\n" + "\n".join(broken)


def test_settings_md_lists_every_name_in_env_example() -> None:
    """docs/settings.md says it has all of them."""
    names = re.findall(
        r"^#? ?([A-Z][A-Z0-9_]+)=", (REPO / ".env.example").read_text(), re.MULTILINE
    )
    assert len(names) > 20
    settings = (REPO / "docs" / "settings.md").read_text()
    missing = [n for n in names if f"`{n}`" not in settings]
    assert not missing, f"add to docs/settings.md: {missing}"


def test_the_docs_index_links_every_page() -> None:
    index = (REPO / "docs" / "README.md").read_text()
    pages = [p.name for p in sorted((REPO / "docs").glob("*.md")) if p.name != "README.md"]
    missing = [name for name in pages if f"({name}" not in index]
    assert not missing, f"add to docs/README.md: {missing}"


def test_docs_pages_named_outside_the_docs_exist() -> None:
    """Code, comments, scripts and .env.example send people to docs/ pages by name."""
    files = [REPO / ".env.example", REPO / "AGENTS.md"]
    files += [p for d in ("src", "scripts", "api") for p in sorted((REPO / d).rglob("*"))]
    missing = []
    for path in files:
        if path.suffix not in ("", ".example", ".py", ".html", ".txt", ".md", ".sh", ".js", ".mjs"):
            continue
        if not path.is_file():
            continue
        for name in re.findall(
            r"(?<![\w/])docs/(?:maintainers/|audits/)?[\w-]+\.md", path.read_text()
        ):
            if not (REPO / name).exists():
                missing.append(f"{path.relative_to(REPO)}: {name}")
    assert not missing, missing


def test_the_public_guides_name_no_version() -> None:
    """A version written into a guide is wrong after the next release."""
    found = []
    for path in sorted((SRC / "templates" / "site").glob("*.html")):
        found += [f"{path.name}: {m}" for m in re.findall(r"\b0\.\d+\.\d+\b", path.read_text())]
    assert not found, found


# --- Deploys: `vercel deploy` never uploads a secrets file ----------------------------------


def _vercelignore_patterns() -> list[str]:
    lines = (REPO / ".vercelignore").read_text().splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith(("#", "!"))]


def _ignored(path: str, patterns: list[str]) -> bool:
    import fnmatch

    parts = path.split("/")
    for pattern in patterns:
        anchored = pattern.startswith("/")
        body = pattern.strip("/")
        if anchored:
            if fnmatch.fnmatch(parts[0], body) and (pattern.endswith("/") <= (len(parts) > 1)):
                return True
        elif any(fnmatch.fnmatch(part, body) for part in parts):
            return True
    return False


@pytest.mark.parametrize(
    "secret",
    [".env", ".env.production", "client_secret_123.json", "token.json", "credentials.json"],
)
def test_vercelignore_keeps_secret_files_out_of_a_deploy(secret: str) -> None:
    assert _ignored(secret, _vercelignore_patterns()), secret
    assert _SECRET_FILES.search(secret)


def test_vercelignore_keeps_every_file_the_deploy_needs() -> None:
    patterns = _vercelignore_patterns()
    dropped = [f for f in _git_files() if _ignored(f, patterns) and f != ".env.example"]
    assert not dropped, f".vercelignore would leave files out of the deploy: {dropped}"
    for needed in ("vercel.json", "requirements.txt", "api/index.py", "pyproject.toml"):
        assert not _ignored(needed, patterns), needed


# --- One word for each thing (docs/glossary.md), and claims the code can keep --------------------

_PUBLIC_TEXT = (
    "README.md",
    "docs/*.md",
    "src/botrbac_server/site_pages.py",
    "src/botrbac_server/templates/**/*.html",
    "src/botrbac_server/templates/**/*.txt",
    "src/botrbac_server/chat_app/*.html",
)

_NOT_AGAIN: tuple[tuple[str, str], ...] = (
    (r"\bunticks? (?:it|a|an|the) (?:file|folder|item)?\b", "the dashboard's button says Remove"),
    (r"give (?:each|every|an?) (?:AI )?(?:agent|assistant) (?:a|its) role", "say access level"),
    (r"Allow Bot RBAC to access", "the button says Connect Google Drive, Connect Notion, ..."),
    (r"\bUnknown client\b", "say what happened and what to do"),
    (
        r"(?:never|not) (?:\w+ ){0,8}?used to train a model",
        "only true of Bot RBAC, not of the assistant's maker",
    ),
    (r"Terminal (?:→|›|>) Activity\b", "the tab is called Agent activity"),
)


@pytest.mark.parametrize(("pattern", "why"), _NOT_AGAIN)
def test_replaced_words_do_not_come_back(pattern: str, why: str) -> None:
    found = []
    for glob in _PUBLIC_TEXT:
        paths = sorted(REPO.glob(glob))
        assert paths, f"nothing matches {glob}: update _PUBLIC_TEXT"
        for path in paths:
            text = re.sub(r"\s+", " ", path.read_text())
            found += [
                f"{path.relative_to(REPO)}: …{text[max(0, m.start() - 40) : m.end() + 40]}…"
                for m in re.finditer(pattern, text, re.IGNORECASE)
            ]
    assert not found, f"{why}:\n" + "\n".join(found)


def test_an_assistant_has_an_access_level_not_a_role() -> None:
    """A role is a tool role, on Terminal pages (docs/glossary.md)."""
    phrase = re.compile(
        r"(?:app|assistant|connection)(?:’|')s (?:own )?role\b"
        r"|\broles? (?:for|of|per) (?:(?:each|every|an|the) )?(?:connected )?"
        r"(?:assistant|app|connection)\b"
        r"|(?:app|assistant)s? (?:gets? |has |have )?(?:a|its|their) role\b",
        re.IGNORECASE,
    )
    # Explains RBAC in general, and says that Bot RBAC calls the role an access level.
    explainer = SRC / "templates" / "site" / "access_control.html"
    assert "Bot RBAC calls it the access level" in explainer.read_text()
    found = []
    for path in sorted((SRC / "templates").rglob("*.html")):
        if path != explainer:
            text = re.sub(r"\{#.*?#\}|<[^>]+>", "", path.read_text(), flags=re.DOTALL)
            found += [f"{path.name}: {m[0]}" for m in phrase.finditer(re.sub(r"\s+", " ", text))]
    assert not found, f"say access level or file list: {found}"


def test_pages_carry_no_stage_tags_and_no_arrows() -> None:
    """Which parts are new is in README.md. Pages show no Beta or Experimental tag, and
    write a path through a menu with commas instead of arrows."""
    found = []
    for path in sorted((SRC / "templates").rglob("*.html")):
        text = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.DOTALL)
        found += [f"{path.name}: {m[0]}" for m in re.finditer(r"[›→↔»▸▾]", text)]
        if path.parent.name == "templates":
            tags = re.finditer(r">\s*(Beta|Experimental)\s*<", text)
            found += [f"{path.name}: {m[1]}" for m in tags]
    assert not found, found


def test_sentences_on_the_pages_use_the_curly_apostrophe() -> None:
    """`pages/` and `connections.py` write only for people. Log lines and docstrings are
    left alone, and so is everything an assistant reads."""
    straight = re.compile(r"[a-z]'(?:s|t|re|ve|ll|d|m)\b", re.IGNORECASE)
    logged = {"debug", "info", "warning", "error", "exception"}
    found = []
    for path in sorted([*(SRC / "pages").glob("*.py"), SRC / "connections.py"]):
        tree = ast.parse(path.read_text())
        skipped: set[ast.AST] = set()
        for node in ast.walk(tree):
            log_call = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in logged
            )
            if log_call or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                skipped.update(ast.walk(node))
        found += [
            f"{path.name}:{node.lineno}: {node.value[:60]}"
            for node in ast.walk(tree)
            if node not in skipped
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and straight.search(node.value)
        ]
    assert not found, f"write ’ instead of ': {found}"
