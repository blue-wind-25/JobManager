# RDD_027 - on_idle after home_rw, also when no job ran

Date: 2026-12-15. Status: resolved (owner, 2026-12-15: "make the fix"), found on the CM5 after a reboot: the data
mount, read-only in fstab, stayed writable with an empty queue. Amends RDD_014.

## Problem

`on_idle` was due only when the machine was `busy`, which only a starting job makes it (`on_first_start`). But
`home_rw` also makes the mount writable, and no job need follow:
- a daemon started at boot with the mount read-only and nothing queued;
- a change on an idle machine that starts nothing (`jm config k=v`, `jm clean`, a held submit).

The mount then stayed writable until some later job had run and ended.

## Decision

- When `home_rw` has made the home writable, jm writes `STATE/home_rw` (the UTC time). While that file exists and
  nothing runs, `on_idle` is due after `idle_after`, as after a job; the file is removed just before the hook runs.
- For this case the wait is at least 2 s, so that with `idle_after = 0` the command that needed the home writable
  still gets to write.
- A home made writable by other means (the owner ran `data-rw.sh`) leaves no such file: jm does not touch it.
- `on_idle` still runs once: if it fails (EBUSY), it is not retried until the next busy period or `home_rw`.

## Rejected

- Marking the machine `busy` after `home_rw`: `on_first_start` would be skipped for the next job, and the two hooks
  may be different commands (RDD_014).
- Running `on_idle` whenever the home is writable and nothing runs: it would undo a remount made by hand.
