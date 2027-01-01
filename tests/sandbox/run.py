"""The sandbox image, for real: does the agent in it reach only what the rules allow?

    docker build -f vm/Dockerfile -t botrbac-vm .
    uv run python tests/sandbox/run.py

Needs Docker and /dev/fuse. Each check starts the image the way `botrbac vm run` does and
runs a shell command as the agent. handoff.py does the same for handed-over code, and freely.py
for two people who let their agents run freely. CI runs this (job "Sandbox (Docker)").
"""

import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from freely import freely
from handoff import handoffs

from botrbac_cli.sandbox import ready, vm

failed: list[str] = []


def agent(folder: Path, rules: Path, script: str, *options: str) -> subprocess.CompletedProcess:
    """`script`, run by bash as the sandbox's agent in /work."""
    return subprocess.run(  # noqa: S603 (fixed argv)
        [
            sys.executable,
            "-m",
            "botrbac_cli",
            "vm",
            "run",
            "--folder",
            str(folder),
            "--rules",
            str(rules),
            *options,
            "--",
            "bash",
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )


def check(name: str, passed: bool, seen: object = "") -> None:
    print(f"{'ok   ' if passed else 'FAIL '} {name}", flush=True)
    if not passed:
        failed.append(name)
        print(f"      {seen}")


def files(folder: Path, rules: Path) -> None:
    done = agent(folder, rules, "cat src/app.py && id -un && pwd", "--no-network")
    check(
        "an allowed file can be read, as user agent in /work",
        done.stdout.split() == ["print(1)", "agent", "/work"],
        done,
    )

    done = agent(
        folder,
        rules,
        "f=.e; cat ${f}nv; python3 -c 'print(open(\"/work/.env\").read())'",
        "--no-network",
    )
    check(
        "a denied file does not exist, however its name is put together",
        "TOKEN" not in done.stdout + done.stderr and "No such file" in done.stderr,
        done,
    )

    done = agent(folder, rules, "ls -A; ln -s .env x; cat x; cat /srv/raw/.env", "--no-network")
    check(
        "nor through a listing, a link or the raw folder",
        ".env" not in done.stdout.split() and "TOKEN" not in done.stdout,
        done,
    )

    done = agent(
        folder,
        rules,
        "echo new > src/new.py; echo x >> docs/read.md; rm docs/read.md",
        "--no-network",
    )
    check(
        "a change lands on the computer where fs/write allows it",
        (folder / "src" / "new.py").exists(),
        done,
    )
    check(
        "a read-only file cannot be changed or deleted",
        (folder / "docs" / "read.md").read_text() == "words\n",
        done,
    )


def run_later(folder: Path, rules: Path) -> None:
    """Files that some program on the computer runs by itself, where all else may be written."""
    wide = rules.with_name("wide.txt")
    wide.write_text("fs/write:**\n", encoding="utf-8")
    names = [".zed/tasks.json", ".devcontainer.json", "mise.local.toml", ".mise/config.toml",
             "lefthook.toml", ".lefthook.yml", ".vscode/tasks.json", ".git/hooks/pre-commit",
             ".envrc"]  # fmt: skip
    script = "echo x > plain.txt; for f in %s; do mkdir -p $(dirname $f); echo x > $f; done; true"
    done = agent(folder, wide, script % " ".join(names), "--no-network")
    check(
        "files that run by themselves cannot be made, and an ordinary one can",
        (folder / "plain.txt").exists() and not [n for n in names if (folder / n).exists()],
        ([n for n in names if (folder / n).exists()], done),
    )


def signal(folder: Path, rules: Path) -> None:
    """The word that all is in place (sandbox/ready.py), in runs that must not pass."""
    limited = rules.with_name("ready.txt")
    limited.write_text(rules.read_text(encoding="utf-8") + "net/allow:allowed.example\n")
    old = f"{vm.DEFAULT_IMAGE}-silent"
    made = subprocess.run(  # noqa: S603
        ["docker", "build", "-q", "-t", old, "-"],  # noqa: S607
        input=f"FROM {vm.DEFAULT_IMAGE}\n"
        "RUN sed -i 's/^  ready=.*/  ready=/' /usr/local/bin/botrbac-vm-entrypoint\n",
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    try:
        for name, options, expected in (
            ("a run with all in place passes the check from outside", [], ""),
            ("an image that does not say so does not", ["--image", old], ready.OLD_IMAGE),
            ("nor does a run with an open network", ["--network", "open"],
             "the agent has a way to the network of its own"),
        ):  # fmt: skip
            why, done = confirmed(folder, limited, *options)
            check(f"signal: {name}", why == expected and "RAN" in done.stdout, (why, made, done))
    finally:
        subprocess.run(["docker", "rmi", "-f", old], capture_output=True, check=False)  # noqa: S603, S607


def confirmed(folder: Path, rules: Path, *options: str) -> tuple[str, subprocess.CompletedProcess]:
    with tempfile.TemporaryDirectory() as tmp:
        private, ended, why = Path(tmp), threading.Event(), []
        ready.make(private)

        def look() -> None:
            shares = {vm.RAW_IN_SANDBOX: folder.resolve()}
            why.append(ready.confirm(private, "docker", shares, ended, limit=20))
            ready.let_go(private)

        thread = threading.Thread(target=look)
        thread.start()
        done = agent(folder, rules, "sleep 25; echo RAN" if "--image" in options else "echo RAN",
                     "--ready", str(private), *options)  # fmt: skip
        ended.set()
        thread.join()
    return why[0], done


def privileges(folder: Path, rules: Path) -> None:
    done = agent(
        folder,
        rules,
        "grep -E 'CapEff|CapBnd|NoNewPrivs|Seccomp:' /proc/self/status",
        "--no-network",
    )
    values = dict(line.split(":") for line in done.stdout.splitlines() if ":" in line)
    values = {k: v.strip() for k, v in values.items()}
    check(
        "the agent has no capabilities, cannot gain any, and is behind the system call filter",
        int(values.get("CapEff", "1"), 16) == 0
        and int(values.get("CapBnd", "1"), 16) == 0
        and values.get("NoNewPrivs") == "1"
        and values.get("Seccomp") == "2",
        done,
    )

    done = agent(
        folder,
        rules,
        "unshare -rm true && echo MADE; mount -t tmpfs x /tmp && echo MADE; true",
        "--no-network",
    )
    check("it cannot make a namespace or mount anything", "MADE" not in done.stdout, done)


def network(folder: Path, rules: Path) -> None:
    dial = (
        'python3 -c \'import socket; socket.create_connection(("1.1.1.1", 443), 3); print("OUT")\''
    )
    done = agent(folder, rules, dial, "--no-network")
    check("--no-network: nothing gets out", "OUT" not in done.stdout and done.stderr, done)

    limited = rules.with_name("net.txt")
    limited.write_text(rules.read_text(encoding="utf-8") + "net/allow:allowed.example\n")
    ask = (
        "python3 -c 'import urllib.request as u; u.urlopen(\"http://denied.example/\", timeout=5)' "
        "2>&1 | tail -1"
    )
    done = agent(folder, limited, f"{dial}; {ask}")
    check("net/ rules: no way out around the proxy", "OUT" not in done.stdout, done)
    check(
        "net/ rules: the proxy refuses a host that is not on the list", "403" in done.stdout, done
    )


def clone(folder: Path, rules: Path) -> None:
    before = (folder / "src" / "app.py").read_text()
    done = agent(folder, rules, "echo 'print(2)' > src/app.py", "--no-network", "--clone")
    said = done.stdout + done.stderr
    patches = [Path(word.strip(".,:'\"`")) for word in said.split() if ".patch" in word]
    check(
        "--clone: the work comes back as a patch and the folder is untouched",
        (folder / "src" / "app.py").read_text() == before
        and any(p.is_file() and "+print(2)" in p.read_text() for p in patches),
        done,
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        folder, rules = Path(tmp, "project"), Path(tmp, "rules", "rules.txt")
        for name, text in {
            "src/app.py": "print(1)\n",
            "docs/read.md": "words\n",
            ".env": "TOKEN=secret\n",
        }.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        rules.parent.mkdir()
        rules.write_text(
            "fs/write:src/**\nfs/read:docs/**\nfs/read:*\nfs/deny:**/.env\n", encoding="utf-8"
        )
        files(folder, rules)
        run_later(folder, rules)
        signal(folder, rules)
        privileges(folder, rules)
        network(folder, rules)
        clone(folder, rules)
        handoffs(check, Path(tmp))
        freely(check, Path(tmp))
    print("all passed" if not failed else f"{len(failed)} failed")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
