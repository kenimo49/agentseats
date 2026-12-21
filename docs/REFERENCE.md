# agentseats reference

Everything agentseats v0 does, in detail. For a short introduction, see the [README](../README.md). 日本語: [REFERENCE.ja.md](REFERENCE.ja.md)

## Requirements

- **Linux** is the main target.
- **WSL2** works, but agentseats sees only inside the WSL VM: memory and processes are the VM's, and apps on the Windows side are not visible.
  Temperature and throttling cannot be read there. For disk it also checks `/mnt/c` (see [How it decides](#how-it-decides)).
  The leftover candidate in `why` (`置き去り`) is listed only with systemd: without it the cgroup has no unit name to tell a leftover from a daemon you started.
- **Python 3.10** or later.
- **No root** and **no dependencies** (standard library only).
- macOS and native Windows are not supported.

The memory wait is read from PSI (`/proc/pressure/memory`).
The WSL2 kernel 5.15 has no PSI, so there agentseats reads `pswpin` in `/proc/vmstat` twice, 0.5 seconds apart, and judges by swap-ins per second instead.
The same fallback is used on any Linux without PSI, and makes `agentseats` about 0.5 seconds slower.
On WSL it also prints ``PSI なし。`wsl --update` で 6.x にすると精度が上がる`` ("no PSI; `wsl --update` to a 6.x kernel makes this more accurate").

## Install

```sh
pipx install git+https://github.com/kenimo49/agentseats
```

or

```sh
pip install --user git+https://github.com/kenimo49/agentseats
```

Both put the `agentseats` command in `~/.local/bin`. Check it with `agentseats --version`.
`agentseats --help` (and `agentseats why --help` and so on) shows a one-line description and examples.

### Shell completion and man page (optional)

`agentseats completion bash|zsh|fish` prints a completion script for subcommands and options:

```sh
eval "$(agentseats completion bash)"   # add to ~/.bashrc
eval "$(agentseats completion zsh)"    # add to ~/.zshrc, after compinit
agentseats completion fish | source    # add to ~/.config/fish/config.fish
```

The man page is [`contrib/man/agentseats.1`](../contrib/man/agentseats.1). Read it in place with `man -l agentseats/contrib/man/agentseats.1`, or install it for your user:

```sh
mkdir -p ~/.local/share/man/man1
cp agentseats/contrib/man/agentseats.1 ~/.local/share/man/man1/
man agentseats
```

### The ledger timer (optional)

Until it has a ledger, agentseats assumes **0.5GB per agent**.
To learn the real size on your machine, run `agentseats record` every 10 seconds with the systemd `--user` timer in [`contrib/systemd/`](../contrib/systemd/):

```sh
git clone https://github.com/kenimo49/agentseats
mkdir -p ~/.config/systemd/user
cp agentseats/contrib/systemd/agentseats-record.service agentseats/contrib/systemd/agentseats-record.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentseats-record.timer
```

- The service runs `~/.local/bin/agentseats record`. If agentseats is installed somewhere else, change `ExecStart=` in the copied `agentseats-record.service`.
- The service runs in your home directory, so the disk free space it records is for the filesystem that holds `~`.
- Once 3 Claude sessions that lived 5 minutes or more have ended, `agentseats` uses the median of their peaks instead of 0.5GB.
- **`AGENTSEATS_STATE_DIR` set in your shell does not reach the timer.** If you set it, add the same value under `[Service]` in the copied `agentseats-record.service`
  (`Environment=AGENTSEATS_STATE_DIR=/path/to/dir`) and run `systemctl --user daemon-reload`.
  Otherwise `record` writes to `~/.local/state/agentseats/` while `ledger` and `agentseats` read the other directory.
- **The same goes for `XDG_STATE_HOME`.** systemd `--user` does not read `~/.bashrc`, so if you set `XDG_STATE_HOME` there,
  also put it in `~/.config/environment.d/` (for example `~/.config/environment.d/xdg.conf` with the line `XDG_STATE_HOME=/path/to/state`)
  and run `systemctl --user daemon-reload`.
- On WSL2, systemd has to be enabled in the distribution for `systemctl --user` to work.

Check that it runs with `systemctl --user list-timers agentseats-record.timer`.

## Usage

### `agentseats`

Measures once and prints the number of free seats, then one line per indicator.
If the machine is full, the first line gives the reasons instead.
It reads the ledger but never writes it.

```
$ agentseats
空き 1 席 (1 本 ≒ 0.9GB の見込み)
空きメモリ: 3.0GB (緑)
メモリの待ち: PSI 3.4% (黄)
ディスク: 残り 48.2GB (緑)
熱: 61℃・throttle なし (緑)
```

Here memory alone would leave 2 seats, but the memory wait is yellow, so it says 1.
On WSL2 (no PSI, no temperature):

```
$ agentseats
空き 9 席 (1 本 ≒ 0.5GB の見込み)
空きメモリ: 5.1GB (緑)
メモリの待ち: pswpin 0/秒 (緑)
ディスク: 残り 31.7GB (緑)
熱: 取れない
PSI なし。`wsl --update` で 6.x にすると精度が上がる
```

| Output | Meaning |
|---|---|
| `空き N 席 (1 本 ≒ X の見込み)` | N seats free (about X per agent) |
| `満席: …` | Full, followed by the reasons |
| `空きメモリ` | Free memory (`MemAvailable`) |
| `メモリの待ち` | Memory wait (PSI, or `pswpin` per second) |
| `ディスク: 残り X` | Disk: X free |
| `熱` | Heat (temperature and CPU throttling) |
| `緑` / `黄` / `赤` | green / yellow / red |
| `取れない` | Could not be read; left out of the verdict |

Disk is measured where you run it, so run it from the directory your agents work in.

### `agentseats why`

Shows what is using the memory: each Claude session with everything it started, heavy processes outside any session,
candidates you could stop to free memory, and big directories.

```
$ agentseats why
セッション 3 本 (重い順)
  1,909MB  pid 4101  site  テスト用アプリ ×5 791MB、Chrome ×7 518MB、本体 359MB、MCP ×7 201MB、シェル ×3 40MB
    478MB  pid 6017  ~     本体 258MB、MCP ×7 220MB
    451MB  pid 5230  blog  本体 421MB、MCP ×8 20MB、シェル ×2 10MB
セッション外 (重い順に 4 本)
  2,016MB                    pid 1265  chrome ×32
    727MB (うち swap 726MB)  pid 9310  python3 notesapp
    612MB                    pid 7781  astro dev ×4
     82MB (うち swap 80MB)   pid 9420  astro.mjs preview
止めると空く候補
  1,103MB                   ~/repos/site で開発サーバが 2 本 (pid 7781 :4321、pid 8120 :4322)
    518MB                   Chrome が 9 時間開きっぱなし: pid 4400 ×7 (セッション pid 4101 site)
    171MB                   MCP の複製: npm exec example-mcp が 3 セッションに 3 本 × 57MB
     82MB (うち swap 80MB)  孤児 (親が PID 1・作業ディレクトリが消えている): 開発サーバ pid 9420 node ~/work/loop/wt-…les/astro/astro.mjs preview --port 4334
ディスクの大物 (12 分前に測った)
  ~/work    25.0GB 以上 (打ち切り)
  ~/.cache  12.4GB
  ~/.npm    3.1GB
  /tmp      0.8GB
```

- **Sessions** (`セッション`), heaviest first. A session is a process whose name is `claude` or starts with `claude-` and that has no `claude` above it,
  together with all its descendants. Each line shows the root pid, the repo name (or the directory outside git) and the memory by kind:
  `本体` the claude process, `シェル` shells, `Chrome`, `テスト用アプリ` test runners and the apps they start, `開発サーバ` dev servers, `MCP`, `LSP`, `その他` other.
- **Outside sessions** (`セッション外`): the 5 heaviest process trees that belong to no session.
- Memory here is resident memory plus swap (`VmRSS` + `VmSwap`), so a process that has been swapped out still counts.
  When part of it is in swap, the size reads `XMB (うち swap YMB)` ("X MB, of which Y MB in swap").
- **Candidates** (`止めると空く候補`), largest first:
  two or more dev servers in the same git root; Chrome under a session open for 6 hours or more;
  orphans (dev servers, MCP servers and Chrome whose parent became PID 1 or `systemd --user`,
  and dev servers, MCP servers, Chrome and test apps whose working directory was deleted (`作業ディレクトリが消えている`), such as a removed git worktree, inside a session or not;
  systemd services and Chrome's crash reporter are left out);
  the same MCP server (same arguments) running in two or more sessions;
  leftovers (`置き去り`): a process tree of any kind whose parent became PID 1 or `systemd --user`, running for an hour or more and using 100MB or more,
  such as an app a test started and left behind (Claude sessions are left out of the tree; only processes in a systemd `….scope`, so not on WSL2 without systemd).
  A process that matches more than one of these is listed once, with the reasons joined by `・`.
  agentseats only lists them. **It never stops or signals any process.**
- Things you run on purpose can be kept out of the candidates with `why.ignore` in the [config file](#config-file) (see [`agentseats ignore`](#agentseats-ignore)).
  The candidates then end with `除外 N 本 (config.toml の why.ignore)` ("N left out"), and `why --json` has the number as `ignored` (always there, 0 when none).
  They still show in the sessions and outside sessions.
- **Big directories** (`ディスクの大物`): the size of `~/.cache`, `~/.npm`, `~/work` and `/tmp`.
  Each directory is cut off after 10 seconds (`以上 (打ち切り)` means "at least this, cut off").
  The result is cached for an hour, and measured again sooner if free space grew by 1GB or more (after a cleanup).

agentseats itself and the shell that started it are not counted.

### `agentseats ignore`

Adds, removes and lists the words in `why.ignore` of the [config file](#config-file), so that neither you nor an agent has to edit it by hand.

```
$ agentseats ignore add "zenn preview"
追加した: zenn preview (/home/you/.config/agentseats/config.toml)
いま当たるもの 1 本: zenn preview (pid 4242)
$ agentseats ignore list
zenn preview
$ agentseats ignore remove "zenn preview"
消した: zenn preview
```

- `add` creates the file (and its directory) when there is none, and does not add a word twice (`もう入っている`, "already there").
  Then it prints what the word matches right now (`いま当たるもの N 本: …`, "N match now", or `いま当たるものはない`, "nothing matches now"):
  each matching process whose ancestors do not match counts once, shown as the heaviest process under it (not a shell) with its pid, up to 5 (`ほか N 本`, "N more").
  Processes in sessions, just started or small count too. agentseats itself and the shell that started it do not.
- `remove` takes the word out (`消した`, "removed"; `入っていない`, "not there").
- `list` prints one word per line, or `why.ignore は空 (agentseats ignore add で足す)` ("empty; add with `agentseats ignore add`").
- Words are normalized before they are stored or compared (see [Config file](#config-file)). An empty word is refused (exit 3).
- It only edits the file. It never stops or signals any process.

### `agentseats ledger`

Shows the ledger: for each command type and repo, the peak memory (median and max), how many times it ran, and the last day it was seen.
`(セッション合計)` rows are whole sessions; the others are single processes.

```
$ agentseats ledger
型                       repo   中央値     最大  回数  最後に見た日
claude (セッション合計)  site  1,210MB  2,140MB    41  2026-12-21
claude (セッション合計)  blog    452MB    610MB    17  2026-12-20
astro dev                site    540MB  1,500MB    23  2026-12-21
claude                   site    360MB    512MB    41  2026-12-21
vitest                   site    210MB    790MB    88  2026-12-21
python3 http.server      -        30MB     31MB     3  2026-12-18
```

The columns are type, repo, median, max, count and last seen. An empty ledger prints `台帳はまだ空 (agentseats record が貯める)` ("the ledger is still empty; `agentseats record` fills it").

### `agentseats record`

Samples once and writes to the ledger. It is meant to be run by the [timer](#the-ledger-timer-optional) every 10 seconds.

```sh
agentseats record
```

- For each process and each Claude session it keeps the peak memory while it lives, and writes one row when it ends.
- Commands are stored as a type: the program name plus its first subcommand, without paths, arguments or ports.
  `node .../astro dev --port 4321` → `astro dev`, `python3 bench/run.py --config a.yaml` → `python3 run.py`, `npx vite` → `vite`, `bash -c '…'` → `bash`.
  `node`, `nodejs`, `npx`, `bunx` and `pnpx` are skipped. Claude is stored by its process name only (its command line holds the whole prompt).
- The repo is the name of the git root of the process's working directory. A git worktree counts as its main repo.
- Once a minute it also writes free memory, PSI, free disk and temperature.
- Rows older than 30 days are folded into totals per type and repo.

### `agentseats completion`

Prints a completion script for bash, zsh or fish to stdout. See [Shell completion and man page](#shell-completion-and-man-page-optional).

```sh
agentseats completion bash
```

### `--json`

The same content as JSON, for scripts. With `--json`, stdout holds nothing but the JSON:

```sh
agentseats --json
agentseats why --json      # or: agentseats --json why
agentseats ledger --json   # or: agentseats --json ledger
```

See [JSON output](#json-output) for what stays stable.

## Exit codes

`agentseats` (no subcommand):

| Code | Meaning |
|---|---|
| 0 | 2 or more seats free |
| 1 | 1 seat left (also the most it says while any indicator is yellow) |
| 2 | Full |
| 3 | Could not measure, or bad arguments (e.g. `agentseats --jsn`) |

On 3, nothing goes to stdout and the error goes to stderr.
`agentseats why` always exits 0, even when it cannot measure.
`agentseats ledger` and `agentseats record` exit 0, or 3 when they fail (for example, when the ledger cannot be read or written).
`agentseats ignore` exits 0, or 3 for an empty word or when the config file cannot be read or written (it is then left as it was).
Any command stopped with Ctrl-C exits 130, without a traceback.
`record` writes each sample in one SQLite transaction, so stopping it halfway leaves the ledger as it was.

Errors always go to stderr; results go to stdout.

From a script or a hook that starts another agent, stop only on 2:

```sh
agentseats >/dev/null
case $? in
  0|1) ;;                                                          # at least 1 seat
  2)   echo "agentseats: full, not starting" >&2; exit 1 ;;        # full
  *)   echo "agentseats: could not judge, starting anyway" >&2 ;;  # 3, 127 (not installed), ...
esac
```

This fails open: if agentseats is broken or missing, your work does not stop, but it cannot catch a full machine either.

For a quick check, `agentseats >/dev/null || echo full` also works.
Note that it prints `full` for every non-zero code: fewer than 2 seats (1), could not measure (3), and agentseats not installed (127).

## How it decides

```
free memory = MemAvailable − reserve (0.5GB)
per agent   = median peak of the Claude sessions in the ledger that lived 5 minutes (300 seconds) or more
              (session plus all descendants, last 30 days)
              0.5GB while fewer than 3 such sessions have ended, or when the ledger cannot be read
seats       = floor(free memory ÷ per agent), at least 0
```

Sessions that lived under 5 minutes, such as a quick `claude -p` from a hook, a status line or cron, are left out of `per agent`
so that they do not pull the median down to their size. `agentseats ledger` still shows them, and `per_agent_sessions` in the [JSON output](#json-output)
tells how many sessions the median came from.

Then each indicator is green, yellow or red:

- any **red** → full (0 seats)
- any **yellow** → at most 1 seat
- an indicator that cannot be read (`取れない`) is left out

| Indicator | What it reads | Yellow | Red |
|---|---|---|---|
| Free memory (`空きメモリ`) | `MemAvailable` in `/proc/meminfo` | — | below reserve 0.5GB + 1 agent (0 seats) |
| Memory wait (`メモリの待ち`) | `some avg10` in `/proc/pressure/memory` | ≥ 2% | ≥ 10% |
| Memory wait without PSI | `pswpin` in `/proc/vmstat`, per second over 0.5 seconds | ≥ 200/s | ≥ 1000/s |
| Disk (`ディスク`) | `statvfs` free space of the current directory; on WSL the smaller of that and `/mnt/c` | < 20GB | < 10GB |
| Heat (`熱`) | highest `/sys/class/thermal/thermal_zone*/temp`, and the sum of `/sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count` | temperature ≥ 85℃ | throttle count went up in the last 5 minutes |

- The throttle count is compared with the value from the previous run (kept in `~/.cache/agentseats/last.json`). The first run and the first run after a reboot count as no increase.
- When neither temperature nor throttle count can be read (as on WSL), heat shows `取れない` and is left out.
- Load average and swap usage are not used.
- The thresholds are fixed in v0 (constants in [`src/agentseats/judge.py`](../src/agentseats/judge.py)). The [config file](#config-file) does not change them.

## Config file

`~/.config/agentseats/config.toml`, or `$XDG_CONFIG_HOME/agentseats/config.toml` when `XDG_CONFIG_HOME` is an absolute path.
It is optional: without it agentseats works as described above and does not warn.
For now it holds one setting, what `agentseats why` should not list as a candidate:

```toml
[why]
# 候補に出さないもの。コマンドの型 (台帳と同じ正規化) か、cmdline の部分一致
ignore = ["zenn preview", "probe_server.py"]
```

- A process matches a word when its command type (normalized as in the [ledger](#agentseats-record): `node …/.bin/zenn preview` → `zenn preview`) is the word,
  or when its command line contains the word. Claude itself is matched by its type (process name) only, since its command line holds the whole prompt.
  Case matters: `Zenn Preview` does not match `zenn preview`.
- Words are normalized when read and when added: full-width letters, digits and spaces become half-width (NFKC) and spaces at both ends are removed.
  An empty word is dropped with one warning on stderr; the others still apply.
- A matching process and all its descendants are taken out before the candidates are worked out,
  so a leftover is measured again without them (and dropped if it is now under 100MB), and duplicate dev servers are counted again.
  The rest of the same tree can still be listed, such as something left running in another pane of the same tmux.
- They are taken out of the candidates only. Sessions and the heaviest processes outside sessions still show them, so their memory stays visible.
- `why` ends the candidates with `除外 N 本 (config.toml の why.ignore)`: the number of candidate lines that would have been listed without `ignore` and are gone.
  `why --json` has it as `ignored`.
- When the file cannot be read (broken TOML, `ignore` not an array of strings), `why` prints one warning on stderr and leaves nothing out.

Use [`agentseats ignore`](#agentseats-ignore) to change the list. It rewrites only `ignore = [ … ]` under `[why]` (and adds it when missing),
keeping every other line and comment. An array written over several lines is rewritten on one line, so **comments inside the array are lost**
(a comment after the closing `]` stays). It does not write a file it cannot read.

On Python 3.11 and later the file is read with `tomllib`. Python 3.10 has no `tomllib`, so agentseats reads the file itself and understands only
table headers, keys whose value is a string or an array of strings (also over several lines, with comments between the items and a trailing comma), and comments.
On 3.10 anything else (numbers, inline tables, multi-line strings, quoted or dotted keys) gets the warning and nothing is left out.

## JSON output

`agentseats --json` prints one line. Pretty-printed:

```json
{
  "seats": 0,
  "per_agent_bytes": 536870912,
  "level": "red",
  "reasons": ["ディスク 残り 4.9GB (< 10GB)"],
  "metrics": [
    {"name": "空きメモリ", "value": "2.0GB", "level": "green"},
    {"name": "メモリの待ち", "value": "PSI 0.1%", "level": "green"},
    {"name": "ディスク", "value": "残り 4.9GB", "level": "red"},
    {"name": "熱", "value": "54℃・throttle なし", "level": "green"}
  ],
  "per_agent_sessions": 0
}
```

| Key | Type | Meaning |
|---|---|---|
| `seats` | integer | Free seats (the exit code comes from this) |
| `per_agent_bytes` | integer | Expected memory per agent, in bytes |
| `level` | string | `"green"`, `"yellow"` or `"red"` |
| `reasons` | array of strings | Why it is full, one per red indicator. Empty unless `level` is `"red"` |
| `metrics` | array of objects | Always 4, in this order: free memory, memory wait, disk, heat |
| `metrics[].name` | string | Display name |
| `metrics[].value` | string | Display value |
| `metrics[].level` | string or null | `"green"`, `"yellow"`, `"red"`, or `null` when it could not be read |
| `per_agent_sessions` | integer | How many sessions the median in `per_agent_bytes` came from. 0 when it is the default 0.5GB |

What stays stable:

- **The key names and types above, the values of `level` and `metrics[].level`, and the order of `metrics`.
  If any of these change, the version goes up: the minor version while in 0.x, the major version from 1.0 on.**
- `name`, `value` and `reasons` are display text, in Japanese only in v0. They may change (for example to English) without a version bump.
  Pick a metric by its position in `metrics`, not by its `name`.
- `agentseats why --json` and `agentseats ledger --json` are not covered by this promise in v0 and may change.

## Files and privacy

**agentseats sends nothing outside your machine.** It has no network code and no telemetry, and it does not start other programs.
Everything it keeps stays in the files below.

What it reads:

- `/proc`: `meminfo`, `pressure/memory`, `vmstat`, `sys/kernel/osrelease` (to detect WSL), `uptime`,
  and for each process `stat`, `status`, `cmdline`, `cgroup` and the `cwd` link. Plain `agentseats` reads only the first four; `why` and `record` read the processes.
  It never reads `/proc/<pid>/environ`.
- `/sys`: `class/thermal/thermal_zone*/temp` and `devices/system/cpu/cpu*/thermal_throttle/*_throttle_count`.
- `statvfs` of the current directory (and `/mnt/c` on WSL). `why` also walks `~/.cache`, `~/.npm`, `~/work` and `/tmp` for file sizes (not contents).
- The `.git` of each process's working directory, to name the repo (`why` and `record`).
- The [config file](#config-file) (`why` and `ignore`).

What it writes:

| Path | Written by | Contents |
|---|---|---|
| `~/.local/state/agentseats/ledger.sqlite` | `record` | Command type, repo name, peak memory, how long it ran and when it ended (pid and start time while it runs); once a minute free memory, PSI, free disk and temperature |
| `~/.cache/agentseats/last.json` | `agentseats` | The last throttle count and when it last went up (only on machines that have the counter) |
| `~/.cache/agentseats/du.json` | `why` | The measured directories (`~/.cache`, `~/.npm`, `~/work`, `/tmp`), their sizes, free space and the time measured |
| `~/.config/agentseats/config.toml` | `ignore add`, `ignore remove` | The words in `why.ignore` (only when you run them) |

`~/.local/state`, `~/.cache` and `~/.config` above become `$XDG_STATE_HOME`, `$XDG_CACHE_HOME` and `$XDG_CONFIG_HOME` when those are set to absolute paths
(relative paths are ignored). `AGENTSEATS_STATE_DIR` wins over `XDG_STATE_HOME`.

The ledger does not keep full command lines, prompts or full working directory paths.
`agentseats` and `ledger` open it read-only and never create it.

Environment variables it reads:

| Variable | Use |
|---|---|
| `AGENTSEATS_STATE_DIR` | Directory of `ledger.sqlite`, instead of `~/.local/state/agentseats`. Wins over `XDG_STATE_HOME` (not passed to the systemd timer, see [Install](#the-ledger-timer-optional)) |
| `XDG_STATE_HOME` | If absolute, the ledger goes in `$XDG_STATE_HOME/agentseats` instead of `~/.local/state/agentseats` (also needed by the timer, see [Install](#the-ledger-timer-optional)) |
| `XDG_CACHE_HOME` | If absolute, `last.json` and `du.json` go in `$XDG_CACHE_HOME/agentseats` instead of `~/.cache/agentseats` |
| `XDG_CONFIG_HOME` | If absolute, the [config file](#config-file) is `$XDG_CONFIG_HOME/agentseats/config.toml` instead of `~/.config/agentseats/config.toml` |
| `HOME` | `~` in the paths above |

No other environment variables are read.

## Uninstall

```sh
# stop the timer and remove the units
systemctl --user disable --now agentseats-record.timer
rm ~/.config/systemd/user/agentseats-record.service ~/.config/systemd/user/agentseats-record.timer
systemctl --user daemon-reload

# remove the command
pipx uninstall agentseats      # or, if you used pip: pip uninstall agentseats

# remove the ledger and caches
rm -rf ~/.local/state/agentseats ~/.cache/agentseats
rm -rf ~/.config/agentseats    # the config file, if you made one (agentseats ignore add)

# remove the man page, if you installed it
rm -f ~/.local/share/man/man1/agentseats.1
```

If you set `AGENTSEATS_STATE_DIR`, remove that directory as well.
If you set `XDG_STATE_HOME`, `XDG_CACHE_HOME` or `XDG_CONFIG_HOME`, remove the `agentseats` directory under them instead.
If you added `agentseats completion` to your shell's startup file, remove that line.

## Rollback

To go back to an earlier version:

```sh
pipx install --force git+https://github.com/kenimo49/agentseats@<tag>
```

or, with pip:

```sh
pip install --user --force-reinstall git+https://github.com/kenimo49/agentseats@<tag>
```

No version has been tagged yet. Until then, use a commit hash in place of `<tag>`.
