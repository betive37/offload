# offload

Runs CPU-heavy jobs on any Linux server reachable over SSH: the same pinned tools everywhere, results brought back, leftovers removed. No root, no Docker, nothing left running on the server.

```
offload run -- cargo test --locked        # in a copy of this Git working tree, from the same subfolder
offload run --install --get dist -- npm run build   # bring dist/ back, into a new folder below offload-results/
offload run --mem 8 --hours 3 -- pytest   # reserve more memory, allow more time
offload servers                           # what is running where
```

The copy holds what Git tracks or would add. Ignored files (`.venv`, `node_modules`) stay here. So do, tracked or not, `.env*` files (except `*.example`) and links that lead out of the tree, as written or in the end; a line says which. What is in the files is not looked at: do not add a key to Git. Variables of your shell are not passed on; write `env NAME=value` before the command. If a file cannot be copied, nothing is run. Nothing depends on what the command is: each job reserves 4 GB unless `--mem` says otherwise, and packages are installed only with `--install`, by npm or bun as the lock file says. The exit code is the command's own; 125 means that offload itself failed, and it says why.

## Add a server

1. Add a line to `servers.toml`: address, folder, CPU, how many jobs of each kind, memory and disk to leave alone.
2. `offload prepare <name>` installs the tools of `pixi.lock` and runs a short check. Only a server that passed gets jobs.

Run `prepare` again after changing `pixi.toml` or `pixi.lock`. Tool sets that no running job uses are removed then.

## Where a job goes

Every server that takes this kind of job and has the right CPU is asked at once. The first in the list with a free seat, enough memory and enough disk gets it; if all are full the job queues, in order. `offload/rules.py` holds these decisions, `tests/test_rules.py` the same rules as a table.

When the sender ends, is killed or loses its connection, the server stops the job and removes its folder. Whatever even that missed (a server that crashed) is removed by the next job there. Jobs have separate folders, homes and temporary folders, but share one account: this keeps them out of each other's way, it does not protect them from each other. No memory limit is enforced; jobs are the first the kernel stops when memory runs out.

## Model runs

`offload omp -- -p ...` runs a one-shot `omp` on a server when its arguments allow that, and here otherwise; it says why on stderr. The logins stay here: `offload gateway start` runs omp's own login gateway on this machine's loopback, and the server reaches it through the SSH connection of the running job, with a pass that only allows model requests.

A run with tools goes only with `--no-tools --tools <names>`: without `--no-tools`, omp turns on more than the names. `tools_here = false` in `servers.toml` keeps all runs with tools here, as if there were no offload.

Only the program runs there. When the run has tools (read, grep, glob, find, bash), each call comes back through the same connection to a helper process here (`offload/tools.py`), which does it on this machine and returns the result, exactly as it is: it goes on to the model provider, as in a run here. So the run sees exactly the files, services and logins it would see here, and no file is chosen or copied. The run's own files there, with its session record, are in the server's memory (`/dev/shm`, at most 200 MB, readable only by the account), not on its disk, and are removed at the end; when the server swaps, parts can get to its swap space. When the run ends or the connection breaks, everything its commands left running is stopped; a broken run starts again here, from the beginning.

## Develop

`pytest tests` needs no server: it uses the real supervisor and the real tool helper behind stand-ins for ssh and omp. `./install` puts the committed state into `~/.local/opt/offload` and links `~/.local/bin/offload` to it.
