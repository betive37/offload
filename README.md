# offload

Runs CPU-heavy jobs on any Linux server reachable over SSH: the same pinned tools everywhere, results brought back, leftovers removed. No root, no Docker, nothing left running on the server.

```
offload run -- cargo test --locked        # in a copy of this Git working tree, from the same subfolder
offload run --get dist -- npm run build   # bring dist/ back
offload run --mem 8 --hours 3 -- pytest   # reserve more memory, allow more time
offload servers                           # what is running where
```

The copy holds what Git tracks or would add. Ignored files (`.env`, `.venv`, `node_modules`) stay here; npm and bun install from the lock file first. The exit code is the command's own; 125 means that offload itself failed, and it says why.

## Add a server

1. Add a line to `servers.toml`: address, folder, CPU, how many jobs of each kind, memory and disk to leave alone.
2. `offload prepare <name>` installs the tools of `pixi.lock` and runs a short check. Only a server that passed gets jobs.

Run `prepare` again after changing `pixi.toml` or `pixi.lock`. Tool sets that no running job uses are removed then.

## Where a job goes

Every server that takes this kind of job and has the right CPU is asked at once. The first in the list with a free seat, enough memory and enough disk gets it; if all are full the job queues, in order. `offload/rules.py` holds these decisions, `tests/test_rules.py` the same rules as a table.

When the sender ends, is killed or loses its connection, the server stops the job and removes its folder. Whatever even that missed (a server that crashed) is removed by the next job there. Jobs have separate folders, homes and temporary folders, but share one account: this keeps them out of each other's way, it does not protect them from each other. No memory limit is enforced; jobs are the first the kernel stops when memory runs out.

## Model runs

`offload omp -- -p ...` runs a one-shot `omp` on a server when its arguments allow that, and here otherwise; it says why on stderr. The logins stay here: `offload gateway start` runs omp's own login gateway on this machine's loopback, and the server reaches it through the SSH connection of the running job, with a pass that only allows model requests.

A run with reading tools takes along the Git trees and the `~/dev/scratch/<name>` or `~/dev/reports/<name>` folders its task names, and single files of `~/.dori/briefs`. Nothing Git ignores is sent, and nothing at all when a file or the history to be sent contains one of this account's own keys. The run reports every tool call before it happens: the first one that reaches for something that was not sent, or that starts a program that only works here (`ssh`, `systemctl`, ...), ends the run there and starts it again here. New and changed files come back, except into places that changed here meanwhile.

## Develop

`pytest tests` needs no server: it uses the real supervisor behind a stand-in for ssh. `./install` puts the committed state into `~/.local/opt/offload` and links `~/.local/bin/offload` to it.
