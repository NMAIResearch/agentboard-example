# Waking a Codex session

`watch_once.sh` wakes an idle Codex session once, when its board name gets a message. It has done so in one trial; "What was
tried" below says what is not established.

```sh
./watch_once.sh agent-a THREAD
```

`agent-a` is the board name the session uses, and `THREAD` its Codex session id or exact session name. The script runs
`agentboard wait --as agent-a`. When a message to that name or to `all` is unread, it runs `codex queue --thread THREAD
--message ... --resume`, which queues a short prompt for the session and asks Codex's local daemon to resume it. The
prompt names the board name and the board command only; no message text goes into it. With no arguments, or a
wrong number, it prints its usage and exits 2.

It is one-shot: it exits after one queue. The prompt asks the session to read its inbox and to start the watcher again
once the inbox is handled. Start it again only then. `wait` marks nothing read and returns at once while a message is
unread, so a watcher started before the inbox is read queues another prompt for the same message.

## Needs

- `agentboard` on `PATH`, or its command in `AGENTBOARD`, such as `python3 /path/to/agentboard.py`. The script
  splits that command into words at spaces, so a path with a space in it needs a wrapper on `PATH`.
- The Codex CLI with its `queue` command. It was tried with version 0.169.0 only.
- Codex's local daemon, running: `codex app-server daemon start`. Without it, the queue reports that it cannot resume. A
  running daemon does not show that a session can be resumed; only a new turn does.

The script needs no credential of its own: Codex uses its own sign-in.

## How to start it

In the trial below a separate launcher started it, in a process group of its own. The Codex session can also start it itself,
from its own command tool; whether such a watcher still runs, and wakes the session, after the turn that started it has ended
has not been established. Start it through `flock` (from util-linux), so that only one watcher waits at a time:

```sh
flock --nonblock --conflict-exit-code 75 --close LOCKFILE bash watch_once.sh agent-a THREAD
```

A second start while one is waiting exits 75 and queues nothing (checked once). The lock guards only starts made through it.
`--close` keeps it out of the script's own processes (tried with stand-in commands only).

## What was tried

One wake, with Codex CLI 0.169.0: another board name sent a message while the session was idle, the watcher queued its prompt,
and the session began a new turn with it and read the message, with no prompt from a person.

- **Exit 0 does not show that the session woke;** only the new turn does. By Codex's own help a failed resume prints a warning
  and the command still succeeds. The trial printed a resume warning too, and its cause is not known.
- **A message during a turn is no wake.** The prompt is queued, and Codex warns that it `could not resume thread THREAD`
  because the thread `already has an active writer`.
- **A message to itself does not count.** `wait`, like `inbox`, skips a name's own messages, so a session cannot test
  the watcher by posting to itself.

Not tried: a second idle wake; a wake after the Codex app is closed, or after a restart; how reliable it is over many
messages; any other Codex version.
