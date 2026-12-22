# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.0.1] - 2026-12-22

### Changed

- The README (and `docs/README.ja.md`) is now a short introduction; every detail moved, unchanged, to `docs/REFERENCE.md` and `docs/REFERENCE.ja.md`.
- `pyproject.toml` has the PyPI metadata (readme, license, project URLs), and the README links are absolute so they work on PyPI.
- Publishing a GitHub Release builds the wheel and sdist, signs them with build provenance, attaches them to the release and uploads them to PyPI (trusted publishing). CodeQL runs on pushes and pull requests.

### Added

- Reading the indicators once: `MemAvailable`, memory PSI, `pswpin` / `pswpout`, free disk (`statvfs`), temperature and CPU throttle counters,
  with WSL detection (on WSL, disk is the smaller of the current directory and `/mnt/c`).
- `agentseats`: the number of free seats, green / yellow / red per indicator, exit codes (0 = 2 or more seats, 1 = 1 seat, 2 = full, 3 = could not measure or bad arguments) and `--json`.
  Without PSI, the memory wait is judged by swap-ins per second.
- Grouping the process tree into Claude sessions (descendants included), with the kind of each process
  (claude itself, shell, Chrome, test app, dev server, MCP, LSP, other). agentseats itself and the shell that started it are not counted.
- `agentseats why`: memory per session and kind, the heaviest processes outside sessions, candidates to stop
  (duplicate dev servers, long-open Chrome, orphans, MCP servers duplicated across sessions) and big directories (`du`, cached for an hour).
  It never stops any process.
- Ledger: `agentseats record` keeps the peak memory per normalized command, repo and session in `~/.local/state/agentseats/ledger.sqlite`,
  `agentseats ledger` shows it, and `agentseats` uses the median session peak once 3 sessions have ended.
  Includes a systemd `--user` timer example in `contrib/systemd/`.
- CLI conventions: `--help` on every command with a one-line description and examples,
  `agentseats completion bash|zsh|fish` for shell completion, and a man page in `contrib/man/agentseats.1`.
  Ctrl-C exits 130 without a traceback, and `--json` puts nothing but JSON on stdout.
  The ledger and caches follow `XDG_STATE_HOME` and `XDG_CACHE_HOME` when they are absolute paths (`AGENTSEATS_STATE_DIR` still wins).
  `agentseats ledger` reads a ledger left empty by an interrupted first `record` as empty instead of failing.
- `agentseats why` lists leftovers (`置き去り`, `--json` type `leftover`): a process tree of any kind whose parent became PID 1 or `systemd --user`,
  running for an hour or more and using 100MB or more (RSS + swap), such as an app a test started and left behind.
  The tree counts all descendants except Claude sessions, and trees already listed as another candidate are not counted twice.
  Only processes in a systemd scope are listed, so not on WSL2 without systemd.
- A config file, `~/.config/agentseats/config.toml` (`$XDG_CONFIG_HOME` when absolute). For now it holds only `[why] ignore`:
  `agentseats why` leaves out of the candidates whatever matches one of its words, by command type (as in the ledger) or part of the command line.
  Matching processes and their descendants are taken out before the candidates are worked out, so leftovers and duplicate dev servers are measured again without them;
  sessions and the heaviest processes outside sessions still show them. The candidates end with `除外 N 本 (config.toml の why.ignore)`, and `why --json` adds `ignored`.
  A file that cannot be read gets one warning on stderr and nothing is left out. Python 3.10 (no `tomllib`) reads table headers, strings, arrays of strings and comments.
- `agentseats ignore add|remove|list` edits `why.ignore` without touching other lines or comments, creating the file when needed;
  `add` also prints what the word matches right now.
- A Claude Code skill in `.claude/skills/agentseats/SKILL.md`: when to run `agentseats`, how to read `why`, and adding to `why.ignore` only after asking.

### Fixed

- `agentseats why` missed processes left running after a session.
  Memory now counts swap (`VmRSS` + `VmSwap`) for session totals, the heaviest processes outside sessions and the order of candidates,
  shown as `XMB (うち swap YMB)` when part of it is in swap, and `--json` adds `swap_bytes`.
  `astro preview` and `vite preview` are dev servers, also when started as `node .../astro.mjs` or `vite.js`.
  Dev servers, MCP servers, Chrome and test apps whose working directory was deleted (a removed git worktree) are listed as orphans, inside a session or not,
  and a process that matches more than one candidate is listed once. The ledger still records peak RSS.
- `agentseats` expected far too little memory per agent (`1 本 ≒ 0.2GB`) when most Claude sessions in the ledger were a quick `claude -p` seen only for a moment.
  The median per agent now counts only sessions that lived 5 minutes (300 seconds) or more, still falling back to 0.5GB below 3 of them;
  `agentseats ledger` still lists every session. `agentseats --json` adds `per_agent_sessions`, how many sessions the median came from (0 with the default 0.5GB).

[Unreleased]: https://github.com/kenimo49/agentseats/compare/v0.0.1...HEAD
[0.0.1]: https://github.com/kenimo49/agentseats/releases/tag/v0.0.1
