# Sandbox in a VM of its own (design, and an untested prototype)

**Status: experimental. A design, plus a prototype launcher that has not been run on a real VM.** `botrbac vm run
--backend lima` and [`vm/lima/botrbac.yaml`](../vm/lima/botrbac.yaml) exist and their `--dry-run`
output is tested, but no VM was booted while writing them: the machine they were written on has no
KVM. Lima 1.0.7's `limactl validate` and `limactl create` accepted the generated config there (for
both `vz` and `qemu`), which checks its syntax and fields, not that the VM works.

Today's sandbox ([sandbox-vm.md](sandbox-vm.md)) is a container. This page compares that with a
Linux VM per run, says which we should build, and how to try the prototype.

Statements marked *(unverified)* are from memory or estimates, not from a source fetched while
writing this page or a measurement.

## What we have now: a container in a shared VM

```
macOS / Windows                                     Linux
 └─ Docker Desktop's VM (one Linux kernel)           └─ the host's own kernel
     ├─ botrbac sandbox  (SYS_ADMIN, apparmor=unconfined, seccomp on the agent)
     ├─ your other containers
     └─ Docker's own daemon
```

- The container keeps `CAP_SYS_ADMIN` so its root can mount FUSE, and on Ubuntu hosts
  `apparmor=unconfined`. The agent itself has no capabilities and a seccomp filter
  (`botrbac vm confine`) refuses namespaces and mounts, but root in the container (the FUSE
  process) holds a wide capability on a **shared kernel**.
- A kernel bug that the agent can reach (through any syscall the filter allows, or through FUSE
  itself) reaches that kernel. On Linux that is the host. On macOS and Windows it is Docker
  Desktop's VM, which also runs every other container and the Docker daemon, whose socket can
  start a privileged container. So an escape there is close to an escape to your account
  *(the last step is unverified: it depends on what Docker Desktop shares into its VM)*.
- Good: one image for every computer, starts in about a second *(unverified, typical)*, file
  sharing is whatever Docker Desktop provides (virtiofs on recent macOS versions, *unverified*).

## The options

| | Isolation | Start | File sharing | Where |
| --- | --- | --- | --- | --- |
| Container in Docker Desktop's VM (now) | Shared kernel; container root keeps `SYS_ADMIN` | ~1 s *(unverified)* | Docker Desktop's | everywhere Docker runs |
| **Lima VM**, `vmType: vz` (macOS) / `qemu` (Linux) | A kernel per VM | tens of seconds to boot a cloud image *(unverified)*; the first one also downloads it | virtiofs (vz), 9p (qemu) [1] | macOS 13+, Linux with KVM |
| QEMU/KVM directly | A kernel per VM | as Lima (Lima drives QEMU) | 9p, or virtiofs with `virtiofsd` | Linux with `/dev/kvm` |
| Firecracker | A kernel per VM, minimal device model, jailer | up to 125 ms to the guest's init, ≤5 MiB VMM overhead [2] | **no shared filesystem**: block devices only [3] | Linux with KVM |
| WSL2 / Hyper-V | WSL2: one VM for every distribution *(unverified)*; Hyper-V: a VM each | WSL2 seconds; Hyper-V VM tens of seconds *(unverified)* | WSL2: 9p (Lima says "similar to Lima's 9p mode") [1] | Windows |
| libkrun | A kernel per VM, inside a library (KVM on Linux, Hypervisor.framework on Apple silicon) [4] | sub-second *(unverified)* | virtio-fs [4] | Linux, macOS arm64; Windows "upcoming" [4] |

Notes:

- **Firecracker** fits many short, untrusted jobs on Linux servers. It has no shared folder, so the
  agent's folder would have to be copied into a block device and back, which is the clone mode
  another change adds, not live editing. It does not run on macOS.
- **libkrun** (what `krunvm`, `crun`'s krun handler and Podman's `libkrun` machine use) starts
  fastest and shares files with virtio-fs. Its own security model says "The VM boundary alone does
  not restrict the host resources exposed through those devices" and "Do not treat the virtio-fs
  export path as a sandbox for the VMM process": the VMM process must itself be confined
  (namespaces, its own UID) [5]. Promising for a later step; more to build than Lima.
- **WSL2** runs every distribution in one VM *(unverified)*, which is the shared-VM case again. A
  Hyper-V VM per run is the Windows equivalent of Lima; Lima's `wsl2` type is "experimental" [1].
- **Lima** is the cheapest way to get a VM per folder on macOS and Linux today: one YAML file and
  `limactl`. It is what the prototype uses.

## What a VM of its own buys

- **No `SYS_ADMIN` or `apparmor=unconfined` on a shared kernel.** Inside the VM, the sandbox may
  keep running as a container (the prototype does) with the same flags, but the kernel they apply
  to runs this one sandbox and nothing else. Running the FUSE layer and the agent directly in the
  VM, without Docker, needs no flags at all: root in the guest mounts FUSE.
- **A kernel escape reaches the VM.** What the VM holds is the shared folder (which the agent could
  then write without rules), the rules and audit folders (shared read-only, but a guest root could
  stop writing audit rows) and botrbac's source (read-only). Not your home folder, other projects,
  your SSH agent or Docker's socket. To get further, an attacker needs a hypervisor escape.
- **What it does not buy.** Inside the rules, the agent can still do what it is allowed to. The
  network is the VM's: without an allowlist proxy it reaches the internet as before. A guest root
  can write anything in the shared folder, so for an escape the shared folder is lost either way.

## Rule checks on the host side of the share

Today the rules are checked in the guest (FUSE in the container). After a kernel escape in the
guest, the share itself is unchecked. Checking on the host closes that:

1. **A filtering virtiofsd.** virtiofsd is the host process that serves a folder to the guest. A
   build of it that asks botrbac's rules before each lookup, open, create, rename and unlink
   would make the guest unable to reach a hidden file however it is compromised. Real work: Rust,
   following upstream, and Linux only (macOS's virtiofs server is inside Virtualization.framework
   and cannot be replaced). libkrun has its own virtio-fs server in-process [4], a smaller place to
   add the same check.
2. **Our FUSE layer on the host, exported to the guest.** Mount `botrbac vm fs` over the folder on
   the host and share *that* mount into the VM. Works with any VM type, reuses all of today's
   code. On Linux, FUSE is built in. On macOS it needs macFUSE (a kernel extension, or FSKit on
   recent versions *(unverified)*), which many people cannot or will not install, and on Windows a
   different binding (WinFsp). Sharing a FUSE mount through Virtualization.framework's virtiofs is
   *unverified*.

**Recommendation.**

- **Step 1 (the prototype):** a Lima VM per folder, the same image inside it, FUSE in the guest.
  No new rule code; removes the shared kernel. On macOS this is the practical first step because
  it needs nothing but Lima.
- **Step 2, Linux:** our FUSE layer on the host over the folder, shared into a QEMU/KVM or libkrun
  VM, so the guest never sees an unchecked folder. Then drop Docker inside the VM and run the
  agent directly in the guest.
- **Step 3:** a filtering virtio-fs server (libkrun's, or virtiofsd), so the same holds on macOS
  without macFUSE.

## Threat model

| Attacker | Container in shared VM | Lima VM, FUSE in guest (step 1) | Host-side checks (steps 2–3) |
| --- | --- | --- | --- |
| Agent, within the rules | Stopped by the rules | same | same |
| Agent with a kernel bug | Shared kernel: other containers, Docker's socket | This VM only: the shared folder unchecked, audit stoppable | This VM only: the folder still checked |
| Agent with a hypervisor bug | n/a | Host account | Host account |
| The person who owns the computer | Can change the rules or skip the sandbox | same | same |

## Costs

- **Start.** Making a VM boots a cloud image, runs the provision script (installs Docker) and
  builds the image: minutes the first time *(unverified)*. Later runs start the stopped VM: tens of
  seconds *(unverified)*. The prototype keeps one VM per folder for that reason.
- **Memory and disk.** The template asks for 4 CPUs, 4 GiB of memory and a 20 GiB disk; Lima
  allocates the disk lazily *(unverified)*. One VM per folder adds up; `limactl delete` frees it.
- **File-sharing speed.** Every file operation crosses the VM boundary (virtiofs or 9p) and then
  our Python FUSE layer. Lima notes that with 9p, inotify events are not triggered for nested
  files [1], so file watchers in the guest may miss changes. Not measured.

## Try the prototype (untested)

Needs [Lima](https://lima-vm.io) and a clone of this repository (the VM builds the image from
it).

```
botrbac vm run --backend lima --rules ~/.config/botrbac/vm-rules/rules.txt --dry-run -- bash
botrbac vm run --backend lima --rules ~/.config/botrbac/vm-rules/rules.txt -- bash
```

It writes the VM's config to `<botrbac home>/vm-lima/botrbac-<hash>.yaml` and runs:

1. `limactl create` (first run for this folder) and `limactl start`;
2. in the VM, `docker build` of `vm/Dockerfile` from the source, if the image is not there yet;
3. in the VM, the same `docker run` line as `vm run`, with the guest's paths.

Not with `--backend lima` yet: `--clone`, and `--network rules` or `learn` (with them, the network
proxy and `--secret`). `vm run` refuses those combinations; use `--network open` or `none`.

The VM mounts only the folder (writable, at `/mnt/botrbac/raw`), the audit folder (writable), each
rules folder and botrbac's source (read-only), under `/mnt/botrbac`. It never mounts your home
folder (Lima's own templates do), forwards no SSH agent and no guest port, and runs no
containerd. On macOS it uses `vmType: vz` with virtiofs, on Linux `qemu` with 9p (Lima's virtiofs on
Linux needs the Rust `virtiofsd` and is "experimental" [1]). `-e NAME` takes the value from your
environment, not the VM's. `vm/lima/botrbac.yaml` is the same template with the three
fields left to fill in, for using it by hand.

Known gaps: the VM's mounts are fixed when it is made (delete it after moving the rules or audit
folder); Lima's `propagateProxyEnv` is left at its default (on), so the VM gets your proxy
settings, though the container still gets only what `-e` names; the guest user can `sudo`, which
is the person's own account in the VM, not the agent's.

## Sources

Fetched while writing this page (2026-12-02):

1. Lima, "Filesystem mounts": <https://github.com/lima-vm/lima/blob/master/website/content/en/docs/config/mount.md>
2. Firecracker specification: <https://github.com/firecracker-microvm/firecracker/blob/main/SPECIFICATION.md>
   ("up to 125 ms" from InstanceStart to the guest's `/sbin/init` with a minimal kernel and root
   filesystem and the serial console off; VMM overhead "<= 5 MiB" for 1 vCPU and 128 MiB).
3. Firecracker README: <https://github.com/firecracker-microvm/firecracker> (devices: block, net,
   vsock, entropy, pmem; no shared filesystem).
4. libkrun README: <https://github.com/containers/libkrun>
5. libkrun security model: <https://github.com/containers/libkrun/blob/main/docs/security-model.md>

lima-vm.io and firecracker-microvm.github.io could not be reached from where this was written.
