"""The sandbox VM (`botrbac vm`): an agent in a Linux sandbox that sees a folder only through
rules, with its network behind a proxy that follows the same rules file.

Tier: Experimental (a prototype; may change or be removed). Docs: docs/sandbox-vm.md, and
docs/sandbox-microvm.md for the Lima backend. Needs the `vm` extra for the filesystem.

Nothing outside this package depends on it except `main.py`, which adds the `vm` command:
the hooks, roles and the gateway never import it. The modules:

- `vm.py`        the `botrbac vm` commands and the `docker run` line
- `fsrules.py`   the file rules (pure Python); `fslayers.py` combines several rule files
- `policyfs.py`  the FUSE filesystem that applies them; `denials.py` what it refused lately
- `netrules.py`  the `net/` rules (pure Python); `egress.py` the proxy that applies them
- `marks.py`     marked files: reading one narrows the network; `calls.py` which tool call
  changed, reached and was refused what
- `confine.py`   the seccomp filter the agent runs under
- `vmclone.py`   clone mode; `vmsafe.py` safe defaults; `vmlog.py` `vm policy log`
- `vmlima.py`    the Lima (microVM) backend

Import from the modules; nothing is re-exported here.
"""
