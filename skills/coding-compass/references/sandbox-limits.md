## What cannot be done in the sandbox

`codex`, `opencode`, and `claude` run inside the system sandbox and by default cannot do the following:

- Install or compile dependencies over the network, such as `uv sync` or `maturin`.
- Create a Git worktree with `git worktree add`.
- Start another layer of `bwrap`.
- Open UDP sockets.
- Connect to the systemd session bus, such as `systemd-run --user`.

If a check has to be run on the host machine, do not stop and report that you are blocked: write the check as a script and put it in the directory that `Temp dir:` points to, then state the script path, the command to run, and why in the receipt, and hand it to the supervisor to run on the host.
