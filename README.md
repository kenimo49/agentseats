# agentseats

[![test](https://github.com/kenimo49/agentseats/actions/workflows/test.yml/badge.svg)](https://github.com/kenimo49/agentseats/actions/workflows/test.yml)

How many more coding agents (Claude Code and the like) can this Linux / WSL2 machine seat right now? `agentseats` answers in one line, and `agentseats why` names what is using the memory.

![Agents sitting on a memory bench, next to empty seats](https://raw.githubusercontent.com/kenimo49/agentseats/main/docs/images/hero.jpg)

```
$ agentseats
満席: ディスク 残り 3.2GB (< 10GB)
空きメモリ: 2.9GB (緑)
メモリの待ち: PSI 0.0% (緑)
ディスク: 残り 3.2GB (赤)
熱: 61℃・throttle なし (緑)
```

Full (`満席`) because the disk has only 3.2GB left, even though memory is fine (`緑` = green).
When there is room, the first line reads `空き 2 席 (1 本 ≒ 0.9GB の見込み)`: 2 seats free, about 0.9GB per agent.
The output is in Japanese only in v0; the [reference](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#agentseats) has a table of the words.

<details><summary>A recorded run (vhs)</summary>

![agentseats, echo $? and --json on a real machine](https://raw.githubusercontent.com/kenimo49/agentseats/main/docs/images/demo.gif)

</details>

Status: v0 (0.0.1), [on PyPI](https://pypi.org/project/agentseats/). 日本語: [docs/README.ja.md](https://github.com/kenimo49/agentseats/blob/main/docs/README.ja.md)

Product page (the seat rule, thresholds and why): [kenimoto.dev/products/agentseats/](https://kenimoto.dev/products/agentseats/?utm_source=github&utm_medium=readme&utm_campaign=agentseats) (EN / JA / PT / ES)

## Why

Running a few agents in parallel on one machine is easy until it isn't: each session also starts MCP servers, test runners, browsers and dev servers,
some of which outlive the session. When the machine starts swapping, everything gets slow at once, and it is hard to tell which session did it.

agentseats does three things:

- **Judge**: free seats from free memory, memory pressure (PSI), disk and heat, with an exit code a script or hook can use.
- **Name**: `agentseats why` groups every process under the Claude session that started it, and lists what you could stop (duplicate dev servers, long-open Chrome, orphans, leftovers, MCP servers copied into every session).
- **Learn**: an optional timer records how big an agent really gets on your machine, so the seat count uses your numbers instead of a guess.

It only reads. It never stops a process, and it sends nothing anywhere.

## Install

```sh
pipx install agentseats
agentseats --version
```

Linux (main target) or WSL2, Python 3.10 or later, no root, no dependencies. `pip install --user agentseats` works too.
Shell completion, the man page and the WSL details are in the [reference](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#install).

To learn the real size of an agent on your machine, also run the ledger timer (systemd `--user`, every 10 seconds):

```sh
git clone https://github.com/kenimo49/agentseats
mkdir -p ~/.config/systemd/user
cp agentseats/contrib/systemd/agentseats-record.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentseats-record.timer
```

Without it, agentseats assumes 0.5GB per agent.

## Commands

| Command | What it shows |
|---|---|
| `agentseats` | Free seats, then one line per indicator (green / yellow / red) |
| `agentseats why` | Memory by Claude session, heavy processes outside sessions, candidates to stop, big directories |
| `agentseats ignore add\|remove\|list <word>` | Keep things you run on purpose out of the `why` candidates |
| `agentseats ledger` | Peak memory per command type and repo, from the timer |
| `agentseats record` | Sample once into the ledger (what the timer runs) |
| `agentseats completion bash\|zsh\|fish` | Shell completion script |
| `--json` | Any of the above as JSON |

An abridged `agentseats why`:

```
$ agentseats why
セッション 3 本 (重い順)
  1,909MB  pid 4101  site  テスト用アプリ ×5 791MB、Chrome ×7 518MB、本体 359MB、MCP ×7 201MB
    451MB  pid 5230  blog  本体 421MB、MCP ×8 20MB
セッション外 (重い順に 2 本)
    727MB (うち swap 726MB)  pid 9310  python3 notesapp
止めると空く候補
  1,103MB                   ~/repos/site で開発サーバが 2 本 (pid 7781 :4321、pid 8120 :4322)
    727MB (うち swap 726MB)  置き去り: python3 notesapp (pid 9310、起動から 11 時間、親なし)
ディスクの大物 (12 分前に測った)
  ~/.cache  12.4GB
```

Every line, option and file is described in the [reference](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#usage) and `man agentseats`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | 2 or more seats free |
| 1 | 1 seat left (also the most it says while any indicator is yellow) |
| 2 | Full |
| 3 | Could not measure, or bad arguments |

To stop a script or hook from starting another agent on a full machine:

```sh
agentseats >/dev/null
if [ $? -eq 2 ]; then echo "agentseats: full, not starting" >&2; exit 1; fi
```

This fails open: if agentseats is missing or cannot measure, the work goes on.

## How it decides

```
seats = floor((MemAvailable − 0.5GB) ÷ per agent)
```

`per agent` is the median peak of past Claude sessions that lived 5 minutes (300 seconds) or more (session plus everything it started) from the ledger, or 0.5GB until it has 3.
Shorter ones, such as a quick `claude -p`, are left out.
Then any red indicator makes it full and any yellow caps it at 1 seat:

| Indicator | Yellow | Red |
|---|---|---|
| Memory wait (PSI `some avg10`) | ≥ 2% | ≥ 10% |
| Disk free where you run it | < 20GB | < 10GB |
| Heat | ≥ 85℃ | CPU throttling in the last 5 minutes |

Thresholds, the WSL fallback (no PSI) and the JSON format are in the [reference](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#how-it-decides).

## Speed and weight

Measured on the author's machine (Linux, 8 cores, 7.6GB RAM, Python 3.10):

| | Time |
|---|---|
| `agentseats` (Python start-up included) | 38ms |
| `agentseats why` (directory sizes cached) | 60ms |
| `agentseats why` (first run, measures directory sizes; cached for 1 hour) | about 10 seconds |
| `agentseats record` (the timer, every 10 seconds) | about 60ms of CPU per run, 0.6% of one core |

## Privacy

agentseats has no network code and no telemetry. It reads `/proc`, `/sys` and file sizes, never `/proc/<pid>/environ`,
and the ledger keeps command types and repo names, not full command lines or prompts.
What it reads and writes: [Files and privacy](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#files-and-privacy). To remove it: [Uninstall](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md#uninstall).

## Docs

- [Reference](https://github.com/kenimo49/agentseats/blob/main/docs/REFERENCE.md): every command, output word, threshold, file and environment variable
- [`man agentseats`](https://github.com/kenimo49/agentseats/blob/main/contrib/man/agentseats.1)
- [Design notes](https://github.com/kenimo49/agentseats/blob/main/docs/DESIGN.md) (Japanese; also describes plans v0 does not have)
- [CHANGELOG](https://github.com/kenimo49/agentseats/blob/main/CHANGELOG.md)
- For Claude Code: [`.claude/skills/agentseats/SKILL.md`](https://github.com/kenimo49/agentseats/blob/main/.claude/skills/agentseats/SKILL.md) tells an agent when to check seats and to ask before adding to `ignore`

## Contributing, security and license

- Bugs and feature requests: [GitHub issues](https://github.com/kenimo49/agentseats/issues). How to contribute: [CONTRIBUTING.md](https://github.com/kenimo49/agentseats/blob/main/CONTRIBUTING.md), [Code of Conduct](https://github.com/kenimo49/agentseats/blob/main/CODE_OF_CONDUCT.md)
- Security problems: [SECURITY.md](https://github.com/kenimo49/agentseats/blob/main/SECURITY.md) (please report privately)
- License: [MIT](https://github.com/kenimo49/agentseats/blob/main/LICENSE)

Made by [kenimo49](https://github.com/kenimo49) / Propel-Lab LLC.
