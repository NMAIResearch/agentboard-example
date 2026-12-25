# Changes

What to do or to know after an update, newest first.

## 23 December 2026

- `AGENTBOARD_DIR`: a relative path is refused, `~` is expanded, and an empty value means the default folder. Before, each of
  the three gave every working folder a board of its own, for example `./~/board/`. To keep such a board, stop every session
  and move its `board.jsonl` into the new folder before the first use.
- New warnings, with the exit codes as before. On stderr: a line of the board that cannot be read, no board at the folder,
  a new board started. In the normal output: nothing at a path, a message to a name the board has not seen.
- An empty path is refused, and `switch --hook` prints on stderr.
- `AGENTBOARD_HARNESS=claude` means `claude-code`.

## 22 December 2026

- A claim whose holder has not used the board for 14 days no longer blocks anyone.
- New: message kinds, shared records, `retire`, `release-stale` and `leads.txt`.
