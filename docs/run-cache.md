# Slot-limited run cache (`pipx run --cache-slots`)

`pipx run` normally keeps an unbounded, time-expiring cache of temporary
virtual environments under `$PIPX_HOME/.cache`.  For hosts where several
people or automation jobs run tools and others periodically clean caches,
pipx provides an **explicit, slot-limited, shared** run cache:

```console
pipx run --cache-slots N --spec SPEC APP [ARGS...]
```

and an explicit cleanup command:

```console
pipx run-cache prune
```

The slot cache is stored in `$PIPX_HOME/run_cache` and is completely separate
from the ordinary `pipx run` cache in `$PIPX_HOME/.cache`; the two caches
never read or remove each other's environments.

## Starting a slot-managed run

```console
pipx run --cache-slots N --spec SPEC APP [APP_ARGS...]
```

- `N` must be a decimal positive integer (for example `1`, `4`, or `16`).
- `--spec SPEC` is **required**.  `SPEC` is any package specification accepted
  by pip, e.g. `pycowsay==0.0.0.2`, a wheel path, a local project directory,
  or a VCS/URL spec.
- `APP` is the executable provided by the specification; everything after it
  is passed to the application unchanged, and the application's exit status
  is propagated.

Example:

```console
pipx run --cache-slots 2 --spec pycowsay==0.0.0.2 pycowsay hello world
```

### The limit is fixed per `PIPX_HOME`

The first **valid** use of `--cache-slots` in a given `PIPX_HOME` writes the
limit `N` to `$PIPX_HOME/run_cache/cap`.  From then on that value is the
fixed slot limit for this `PIPX_HOME`:

- passing the same `N` works as usual;
- passing a different `N` (trying to change the limit) exits with status `1`;
- `pipx run-cache prune` removes cached environments but **keeps the cap
  file**, so clearing the cache does not reset the limit.

### Arguments that are rejected (exit status 1)

A `--cache-slots` invocation exits `1` when any of the following holds:

- `N` is not a decimal positive integer (`0`, `-1`, `1.5`, `abc`, an empty
  value, …);
- the stored cap already fixes a different limit;
- `--spec` is missing;
- `--cache-slots` is combined with any of `--path`, `--pypackages`,
  `--no-cache`, or the shared `--global` option.

In slot mode pipx also skips the local `__pypackages__` directory lookup used
by ordinary `pipx run`.  Ordinary `pipx run` (without `--cache-slots`) keeps
its previous behavior exactly.

## How slots and environments work

Each environment occupies **one slot from the moment its directory is
created**, including while it is being installed and after it has become idle.

Environments are distinguished by the group key

```text
(SPEC, APP, selected interpreter, pip/venv install options)
```

so identical concurrent invocations share a single environment, while a
different app, interpreter, spec, or install option gets its own environment
and slot.  Application arguments are **not** part of the key.

- Concurrent calls with the same group install the environment **only once**.
  Other calls wait for that installation; once it is ready, all callers run
  the application in parallel from the shared environment.
- A call that runs or waits on an installation that fails exits with status
  `1`.  The failed environment remains as a placeholder until it is retried
  (the next same-group call takes over and installs again), evicted, or
  pruned.  An environment that has not finished installing is never reused.
- The total number of controlled environments never exceeds `N`.

## Cleanup 1 — automatic eviction when the slots are full

When a new group needs a slot and all `N` slots are occupied, pipx
automatically removes the oldest **idle** controlled environment (one with no
live process using it) and then creates the new environment:

```text
slot full -> choose an idle environment -> delete it -> create the new one
```

If every environment is still in use, the command exits with status `1`
**immediately** — it does not wait for running applications or installations
to finish.  In that case either wait for the users to exit, run
`pipx run-cache prune` after they finish, or raise the fixed cap by using a
fresh `PIPX_HOME` (the cap cannot be changed in place).

## Cleanup 2 — `pipx run-cache prune`

```console
pipx run-cache prune
```

removes **all idle controlled environments** in the current `PIPX_HOME`,
across every group.  It does not wait for users to exit: environments still
being used are skipped and retained.  The command always exits `0`, including
when there is nothing to remove:

```console
$ pipx run-cache prune
Nothing to remove
```

After removing environments it prints the groups it removed, for example:

```console
Successfully removed idle run-cache environment(s):
 - pycowsay (pycowsay==0.0.0.2) [a1b2c3d4e5f60718]
```

### What counts as "in use"

An environment is protected while any of these processes is using it:

1. the pipx call that created the environment;
2. its installation subprocesses (the creating pipx process waits for them);
3. the running application process.

Protection is tracked with lease files containing the holder PID (and, on
Linux, the process start time, so PID reuse cannot confuse the check).  On
Linux the final pipx step replaces the pipx process with the application via
`exec`, keeping the same PID; the lease therefore stays valid through the
interval between install completion and application start, and even if the
application replaces the running program inside the same process.  Protection
lasts until that process exits.

If the application (or the creating call) is force-killed (`SIGKILL`) and no
other process is using the environment, the next `pipx run-cache prune` (or
automatic eviction) removes it.

## Interaction with `pipx interpreter prune`

When `--python PATH` selects a standalone interpreter inside
`$PIPX_HOME/py` (for example
`--python $PIPX_HOME/py/cpython-3.11.9/bin/python3`), every controlled
environment that references that interpreter keeps it alive for the existing
interpreter cleanup:

```console
pipx interpreter prune
```

From the moment a run-cache environment placeholder is created until that
environment is deleted, `pipx interpreter prune` preserves the referenced
interpreter — even when the run-cache environment is idle.  Interpreters not
referenced by any installed pipx venv or run-cache environment are removed
using the previous rules.

If the selected interpreter has already been removed before a slot-managed
run starts, that run exits with status `1` (the interpreter cannot be
resolved).

## Quick reference

| Operation | Command |
| --- | --- |
| Start a slot-managed run | `pipx run --cache-slots N --spec SPEC APP [ARGS...]` |
| Remove all idle slot-cache environments | `pipx run-cache prune` |
| Remove unused standalone interpreters (run-cache references protected) | `pipx interpreter prune` |
| Ordinary cached run (unchanged) | `pipx run SPEC_OR_APP [ARGS...]` |
