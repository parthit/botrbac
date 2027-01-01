"""The signal of the sandbox that all is in place, and the check of it from outside."""

import copy
import json
import threading
from pathlib import Path

import pytest

from botrbac_cli.sandbox import ready, vm

STATUS = """Name:\tpython3
Uid:\t2000\t2000\t2000\t2000
CapInh:\t0000000000000000
CapPrm:\t0000000000000000
CapEff:\t0000000000000000
CapBnd:\t0000000000000000
CapAmb:\t0000000000000000
NoNewPrivs:\t1
Seccomp:\t2
"""
NET = "Inter-|\n face |bytes\n    lo: 0 0\n"
MOUNTS = "30 1 0:5 / / rw - overlay overlay rw\n31 30 0:9 / /work rw - fuse.botrbac b rw\n"
SHARES = {"/srv/raw": Path("/home/ben/work"), "/talk": Path("/home/ben/.b/talk")}


def container() -> dict:
    return {
        "State": {"Running": True},
        "HostConfig": {
            "Privileged": False, "NetworkMode": "bridge", "PidMode": "", "IpcMode": "private",
            "CapAdd": [*vm.ROOT_CAPABILITIES, "CAP_SYS_ADMIN", "NET_ADMIN"],
            "SecurityOpt": ["no-new-privileges", "apparmor=unconfined"],
        },
        "Mounts": [
            {"Destination": "/srv/raw", "Source": "/host_mnt/home/ben/work"},
            {"Destination": "/talk", "Source": "/home/ben/.b/talk"},
            {"Destination": "/srv/rules", "Source": "/home/ben/.b/handoffs"},
        ],
    }  # fmt: skip


@pytest.fixture
def run(tmp_path, monkeypatch):
    """confirm() of one run, with what Docker and the kernel answer."""
    ready.make(tmp_path)

    def confirm(said={"pid": 7, "why": ""}, box=None, status=STATUS, net=NET, mounts=MOUNTS):  # noqa: B006
        answers = {"/proc/7/status": status, "/proc/7/net/dev": net, "/proc/self/mountinfo": mounts}

        def ask(*line):
            assert "c1" in line
            return json.dumps([box or container()]) if "inspect" in line else answers[line[-1]]

        monkeypatch.setattr(ready, "_ask", ask)
        (tmp_path / ready.CONTAINER).write_text("c1")
        if said is not None:
            text = said if isinstance(said, str) else json.dumps(said) + "\n"
            (tmp_path / ready.SHARED / ready.SAID).write_text(text)
        return ready.confirm(tmp_path, "docker", SHARES, threading.Event(), limit=0.3)

    return confirm


def test_a_run_with_all_in_place_passes(run):
    assert run() == ""


@pytest.mark.parametrize("said", [None, "", '{"pid": 7, "why": ""}'])  # the last: half a line
def test_an_image_that_says_nothing_does_not_pass(run, said):
    assert run(said=said) == ready.OLD_IMAGE


@pytest.mark.parametrize(
    "said", ["yes\n", "[]\n", "{}\n", '{"why": ""}\n', '{"pid": "x", "why": ""}\n']
)
def test_nonsense_does_not_pass(run, said):
    assert run(said=said) == "it could not be checked from outside"


def test_what_the_sandbox_itself_found_is_passed_on(run):
    assert run(said={"pid": 7, "why": "there is no program x in it"}).startswith("there is no")


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c["State"].update(Running=False),
        lambda c: c["HostConfig"].update(Privileged=True),
        lambda c: c["HostConfig"].update(NetworkMode="host"),
        lambda c: c["HostConfig"].update(PidMode="host"),
        lambda c: c["HostConfig"].update(IpcMode="container:abc"),
        lambda c: c["HostConfig"]["CapAdd"].append("SYS_PTRACE"),
        lambda c: c["HostConfig"].update(SecurityOpt=[]),
        lambda c: c["Mounts"].append({"Destination": "/home", "Source": "/home/ben"}),
        lambda c: c["Mounts"][0].update(Source="/home/ben"),
        lambda c: c["Mounts"].pop(1),
    ],
)
def test_a_container_that_got_more_does_not_pass(run, change):
    box = copy.deepcopy(container())
    change(box)
    assert run(box=box)


@pytest.mark.parametrize(
    "seen",
    [
        {"status": STATUS.replace("2000", "0")},
        {"status": STATUS.replace("Uid:\t2000", "Uid:\t0")},
        {"status": STATUS.replace("CapBnd:\t0000000000000000", "CapBnd:\t0000000000200000")},
        {"status": STATUS.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")},
        {"status": STATUS.replace("Seccomp:\t2", "Seccomp:\t0")},
        {"status": ""},
        {"net": NET + "  eth0: 1 1\n"},
        {"net": ""},
        {"mounts": MOUNTS.replace("fuse.botrbac", "ext4")},
        {"mounts": ""},
    ],
)
def test_an_agent_that_could_do_more_does_not_pass(run, seen):
    assert run(**seen)


def test_the_wait_stops_when_the_run_ends(tmp_path):
    ready.make(tmp_path)
    ended = threading.Event()
    ended.set()
    assert "ended" in ready.confirm(tmp_path, "docker", SHARES, ended)
