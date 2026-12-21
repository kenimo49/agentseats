# agentseats リファレンス

v0 の動きをすべて書いたもの。短い紹介は [README](README.ja.md)。English: [REFERENCE.md](REFERENCE.md)

## 動作環境 (Requirements)

- **Linux** が主な対象。
- **WSL2** でも動くが、見るのは WSL の VM の中だけ。メモリとプロセスは VM のもので、Windows 側のアプリは見えない。
  温度と throttle は取れない。ディスクは `/mnt/c` も見る (「判定のしかた」の節)。
  `why` の「置き去り」の候補は systemd があるときだけ出す (systemd が無いと cgroup に unit 名が付かず、自分で起動したデーモンと見分けられない)。
- **Python 3.10** 以上。
- **root 不要**、**依存なし** (標準ライブラリだけ)。
- macOS と Windows ネイティブは対象外。

メモリの待ちは PSI (`/proc/pressure/memory`) で見る。
WSL2 の kernel 5.15 には PSI が無いので、`/proc/vmstat` の `pswpin` を 0.5 秒あけて 2 回読み、1 秒あたりの swap-in で代わりに判定する。
PSI の無い Linux でも同じで、そのぶん `agentseats` は 0.5 秒ほど遅くなる。
WSL では ``PSI なし。`wsl --update` で 6.x にすると精度が上がる`` とも出す。

## 入れ方 (Install)

```sh
pipx install git+https://github.com/kenimo49/agentseats
```

または

```sh
pip install --user git+https://github.com/kenimo49/agentseats
```

どちらも `agentseats` コマンドを `~/.local/bin` に置く。`agentseats --version` で確かめる。
`agentseats --help` (`agentseats why --help` なども) で、1 行の説明と使い方の例が出る。

### シェル補完と man ページ (任意)

`agentseats completion bash|zsh|fish` が、サブコマンドとオプションを補完するスクリプトを出す:

```sh
eval "$(agentseats completion bash)"   # ~/.bashrc に書く
eval "$(agentseats completion zsh)"    # ~/.zshrc の compinit より後に書く
agentseats completion fish | source    # ~/.config/fish/config.fish に書く
```

man ページは [`contrib/man/agentseats.1`](../contrib/man/agentseats.1)。その場で読むなら `man -l agentseats/contrib/man/agentseats.1`、自分用に入れるなら:

```sh
mkdir -p ~/.local/share/man/man1
cp agentseats/contrib/man/agentseats.1 ~/.local/share/man/man1/
man agentseats
```

### 台帳の timer (任意)

台帳が無いうちは、**1 本 0.5GB** と見込む。
この PC での実際の大きさを覚えさせるには、[`contrib/systemd/`](../contrib/systemd/) の systemd `--user` timer で `agentseats record` を 10 秒ごとに呼ぶ。

```sh
git clone https://github.com/kenimo49/agentseats
mkdir -p ~/.config/systemd/user
cp agentseats/contrib/systemd/agentseats-record.service agentseats/contrib/systemd/agentseats-record.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentseats-record.timer
```

- service は `~/.local/bin/agentseats record` を呼ぶ。別の場所に入れたなら、コピーした `agentseats-record.service` の `ExecStart=` を直す。
- service はホームディレクトリで動くので、記録するディスクの空きは `~` のあるファイルシステムのもの。
- 5 分以上生きた Claude のセッションが 3 本終わると、`agentseats` は 0.5GB の代わりにそのピークの中央値を使う。
- **シェルで設定した `AGENTSEATS_STATE_DIR` は timer に届かない。** 設定しているなら、コピーした `agentseats-record.service` の `[Service]` に同じ値を書き
  (`Environment=AGENTSEATS_STATE_DIR=/path/to/dir`)、`systemctl --user daemon-reload` する。
  書かないと、`record` は `~/.local/state/agentseats/` に書き、`ledger` と `agentseats` は別のディレクトリを読む。
- **`XDG_STATE_HOME` も同じ。** systemd `--user` は `~/.bashrc` を読まないので、そこで `XDG_STATE_HOME` を設定しているなら
  `~/.config/environment.d/` にも書き (例: `~/.config/environment.d/xdg.conf` に `XDG_STATE_HOME=/path/to/state` の 1 行)、`systemctl --user daemon-reload` する。
- WSL2 で `systemctl --user` を使うには、ディストリビューションで systemd を有効にしておく必要がある。

動いているかは `systemctl --user list-timers agentseats-record.timer` で見る。

## 使い方 (Usage)

### `agentseats`

1 回測って空き席の数を出し、続けて指標を 1 行ずつ出す。
満席なら 1 行目は理由になる。
台帳は読むだけで書かない。

```
$ agentseats
空き 1 席 (1 本 ≒ 0.9GB の見込み)
空きメモリ: 3.0GB (緑)
メモリの待ち: PSI 3.4% (黄)
ディスク: 残り 48.2GB (緑)
熱: 61℃・throttle なし (緑)
```

この例はメモリだけなら 2 席だが、メモリの待ちが黄なので 1 席になる。
WSL2 (PSI も温度も無い) では:

```
$ agentseats
空き 9 席 (1 本 ≒ 0.5GB の見込み)
空きメモリ: 5.1GB (緑)
メモリの待ち: pswpin 0/秒 (緑)
ディスク: 残り 31.7GB (緑)
熱: 取れない
PSI なし。`wsl --update` で 6.x にすると精度が上がる
```

`取れない` 指標は判定から外す。
ディスクは実行した場所で測るので、エージェントが作業するディレクトリで叩く。

### `agentseats why`

何がメモリを使っているかを出す: Claude のセッションごとの内訳 (起動したもの込み)、どのセッションにも属さない重いもの、
止めると空く候補、ディスクの大物。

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

- **セッション** (重い順)。プロセス名が `claude` か `claude-` で始まり、上に `claude` がいないプロセスと、その子孫全部を 1 セッションとする。
  各行は根の pid、repo 名 (git の外ならディレクトリ)、種類別のメモリ:
  `本体` claude、`シェル`、`Chrome`、`テスト用アプリ` テストランナーとそれが起動したアプリ、`開発サーバ`、`MCP`、`LSP`、`その他`。
- **セッション外**: どのセッションにも属さないプロセスの木のうち、重い順に 5 本。
- メモリは常駐分と swap の合計 (`VmRSS` + `VmSwap`) で数える。swap に追い出されたプロセスも重く出る。
  swap があるときだけ `XMB (うち swap YMB)` と添える。
- **止めると空く候補** (大きい順):
  同じ git root で開発サーバが 2 本以上、セッションの下で 6 時間以上開いている Chrome、
  孤児 (親が PID 1 か `systemd --user` になった開発サーバ・MCP・Chrome と、
  作業ディレクトリが消えた (消した git worktree など) 開発サーバ・MCP・Chrome・テスト用アプリ。後者はセッションの中も見る。
  systemd のサービスと Chrome の crash 報告役は除く)、
  同じ MCP (引数まで同じ) が 2 セッション以上、
  置き去り (親が PID 1 か `systemd --user` になったプロセスの木で、種類を問わず、起動から 1 時間以上・100MB 以上のもの。テストが起動して残ったアプリなど。
  Claude セッションは木に入れない。systemd の `….scope` に入っているものだけなので、systemd の無い WSL では出ない)。
  同じプロセスが 2 つ以上に当たるときは 1 行にまとめ、理由を `・` でつなぐ。
  agentseats は出すだけで、**どのプロセスも止めないし、シグナルも送らない。**
- 意図して動かしているものは、設定ファイルの `why.ignore` で候補から外せる (「設定ファイル」の節と `agentseats ignore`)。
  そのとき候補の末尾に `除外 N 本 (config.toml の why.ignore)` と出し、`why --json` には `ignored` (外した本数。0 のときも出す) が付く。
  セッションとセッション外には残る。
- **ディスクの大物**: `~/.cache`・`~/.npm`・`~/work`・`/tmp` の大きさ。
  ディレクトリごとに 10 秒で打ち切る (`以上 (打ち切り)`)。
  結果は 1 時間使い回し、その間に空きが 1GB 以上増えたら (掃除したら) 測り直す。

agentseats 自身と、それを起動したシェルは数えない。

### `agentseats ignore`

設定ファイルの `why.ignore` の語を足す・消す・並べる。人もエージェントも、ファイルを手で書き換えなくて済むように。

```
$ agentseats ignore add "zenn preview"
追加した: zenn preview (/home/you/.config/agentseats/config.toml)
いま当たるもの 1 本: zenn preview (pid 4242)
$ agentseats ignore list
zenn preview
$ agentseats ignore remove "zenn preview"
消した: zenn preview
```

- `add` は、ファイルが無ければ (ディレクトリごと) 作る。同じ語は重ねない (`もう入っている`)。
  続けて、いまその語に当たるものを 1 行出す (`いま当たるもの N 本: …`、無ければ `いま当たるものはない`)。
  当たったプロセスのうち祖先が当たっていないものを 1 本と数え、その下でいちばん重いもの (シェルを除く) の型と pid を 5 本まで並べる (残りは `ほか N 本`)。
  セッションの中のもの・起動したばかりのもの・小さいものも数える。agentseats 自身と、それを起動したシェルは数えない。
- `remove` は語を消す (`消した`。入っていなければ `入っていない`)。
- `list` は 1 行に 1 語。空なら `why.ignore は空 (agentseats ignore add で足す)`。
- 語はそろえてから保存・照合する (「設定ファイル」の節)。空の語は登録しない (終了コード 3)。
- ファイルを書き換えるだけで、どのプロセスも止めないし、シグナルも送らない。

### `agentseats ledger`

台帳を出す: コマンドの型 × repo ごとのピークメモリ (中央値・最大)、回数、最後に見た日。
`(セッション合計)` の行はセッション全体、ほかはプロセス 1 本。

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

台帳が空なら `台帳はまだ空 (agentseats record が貯める)` と出す。

### `agentseats record`

1 回だけサンプリングして台帳に書く。timer から 10 秒ごとに呼ぶためのもの (「台帳の timer」の節)。

```sh
agentseats record
```

- プロセス 1 本ずつと Claude のセッションごとに、生きている間のピークメモリを持ち、終わったら 1 行確定する。
- コマンドは型にして残す: 実行ファイルの名前と最初のサブコマンド。パス・引数・ポートは落とす。
  `node .../astro dev --port 4321` → `astro dev`、`python3 bench/run.py --config a.yaml` → `python3 run.py`、`npx vite` → `vite`、`bash -c '…'` → `bash`。
  `node`・`nodejs`・`npx`・`bunx`・`pnpx` は飛ばす。claude はプロセス名だけ (コマンドラインにプロンプト全文を持つので)。
- repo は、プロセスの作業ディレクトリの git root の名前。git worktree は本体の repo 名にする。
- 1 分ごとに、空きメモリ・PSI・ディスクの空き・温度も 1 行残す。
- 30 日より古い行は、型 × repo の集計に畳む。

### `agentseats completion`

bash・zsh・fish の補完スクリプトを標準出力に出す。入れ方は「シェル補完と man ページ」の節。

```sh
agentseats completion bash
```

### `--json`

同じ内容を JSON で出す (スクリプト向け)。`--json` のとき、標準出力には JSON しか出さない:

```sh
agentseats --json
agentseats why --json      # agentseats --json why でもよい
agentseats ledger --json   # agentseats --json ledger でもよい
```

変わらないと約束する範囲は「JSON 出力」の節。

## 終了コード (Exit codes)

`agentseats` (サブコマンドなし):

| コード | 意味 |
|---|---|
| 0 | 空き 2 席以上 |
| 1 | あと 1 席 (どれかの指標が黄のときも、多くて 1) |
| 2 | 満席 |
| 3 | 測れない・引数の誤り (例: `agentseats --jsn`) |

3 のときは標準出力に何も出さず、エラーを標準エラーに出す。
`agentseats why` は測れなくても 0。
`agentseats ledger` と `agentseats record` は 0、失敗したら (台帳を読めない・書けないなど) 3。
`agentseats ignore` は 0、空の語や、設定ファイルを読めない・書けないときは 3 (ファイルは前のまま)。
どのコマンドも、Ctrl-C で止めたら traceback を出さずに 130 で終わる。
`record` は 1 回分を SQLite の 1 つのトランザクションで書くので、途中で止めても台帳は前のまま。

エラーはいつも標準エラーに、結果は標準出力に出す。

スクリプトや、エージェントを起動する hook から使うときは、2 のときだけ止める:

```sh
agentseats >/dev/null
case $? in
  0|1) ;;                                                          # 1 席以上
  2)   echo "agentseats: full, not starting" >&2; exit 1 ;;        # 満席
  *)   echo "agentseats: could not judge, starting anyway" >&2 ;;  # 3、127 (入っていない) など
esac
```

これは fail-open (判定できなければ止めない)。agentseats が壊れていても入っていなくても作業は止まらないが、その間は満席も見逃す。

手で確かめるだけなら `agentseats >/dev/null || echo full` でもよい。
ただしこれは 0 以外ならいつも `full` と出す: 2 席未満 (1)、測れない (3)、agentseats が入っていない (127) のときも。

## 判定のしかた (How it decides)

```
空きメモリ = MemAvailable − 予備 (0.5GB)
1 本の見込み = 台帳にある Claude セッション (子孫込み、直近 30 日) のうち、5 分 (300 秒) 以上生きたもののピークの中央値
              そのセッションが 3 本未満のとき・台帳を読めないときは 0.5GB
席 = floor(空きメモリ ÷ 1 本の見込み)。0 未満にはしない
```

生きていた時間が 5 分未満のセッション (hook・statusline・cron から一瞬だけ動く `claude -p` など) は、中央値をその大きさに引き下げないよう 1 本の見込みから外す。
`agentseats ledger` には出るまま。中央値に使った本数は `agentseats --json` の `per_agent_sessions` で分かる。

そのうえで、各指標を緑・黄・赤にする:

- どれかが **赤** → 満席 (0 席)
- どれかが **黄** → 多くて 1 席
- 読めない指標 (`取れない`) は判定から外す

| 指標 | 読むもの | 黄 | 赤 |
|---|---|---|---|
| 空きメモリ | `/proc/meminfo` の `MemAvailable` | — | 予備 0.5GB + 1 本に届かない (0 席) |
| メモリの待ち | `/proc/pressure/memory` の `some avg10` | ≥ 2% | ≥ 10% |
| メモリの待ち (PSI が無いとき) | `/proc/vmstat` の `pswpin` の 1 秒あたり (0.5 秒あけて 2 回読む) | ≥ 200/秒 | ≥ 1000/秒 |
| ディスク | 作業ディレクトリの `statvfs` の空き。WSL ではそれと `/mnt/c` の小さいほう | < 20GB | < 10GB |
| 熱 | `/sys/class/thermal/thermal_zone*/temp` の最大と、`/sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count` の合計 | 温度 ≥ 85℃ | 直近 5 分に throttle のカウンタが増えた |

- throttle のカウンタは、前回の値 (`~/.cache/agentseats/last.json`) と比べる。初回と、再起動のあとの初回は増分 0 とみなす。
- 温度も throttle のカウンタも読めないとき (WSL など) は、熱を `取れない` として判定から外す。
- load average と swap の使用量は使わない。
- 閾値は v0 では固定 ([`src/agentseats/judge.py`](../src/agentseats/judge.py) の定数)。設定ファイルでは変わらない。

## 設定ファイル (Config file)

`~/.config/agentseats/config.toml`。`XDG_CONFIG_HOME` が絶対パスなら `$XDG_CONFIG_HOME/agentseats/config.toml`。
無くてもよい。無ければここまでに書いたとおりに動き、警告も出さない。
いまは 1 つだけ、`agentseats why` の候補に出さないものを書く:

```toml
[why]
# 候補に出さないもの。コマンドの型 (台帳と同じ正規化) か、cmdline の部分一致
ignore = ["zenn preview", "probe_server.py"]
```

- プロセスのコマンドの型 (台帳と同じ正規化。`node …/.bin/zenn preview` → `zenn preview`) が語と同じか、cmdline が語を含めば当たる。
  Claude 本体は cmdline にプロンプト全文を持つので、型 (プロセス名) だけを見る。
  大文字・小文字は区別する (`Zenn Preview` は `zenn preview` に当たらない)。
- 語は読むときも足すときもそろえる: 全角の英数字・空白を半角にし (NFKC)、前後の空白を除く。
  空になった語は捨てて標準エラーに 1 行警告し、ほかの語は効かせる。
- 当たったプロセスとその子孫だけを、候補を決める前に取り除く。
  置き去りは残りで測り直し (100MB を下回れば出ない)、開発サーバの重複は残りの本数で数え直す。
  同じ木の残り (同じ tmux の別のペインで止め忘れたものなど) は候補に出る。
- 外すのは候補からだけ。セッションとセッション外には残るので、重さは見えたまま。
- `why` は候補の末尾に `除外 N 本 (config.toml の why.ignore)` と出す。N は、`ignore` が無ければ出ていた候補の行のうち消えた数。
  `why --json` では `ignored`。
- 読めないとき (壊れた TOML、`ignore` が文字列の配列でない) は、`why` は標準エラーに 1 行警告し、何も外さずに続ける。

書き換えは `agentseats ignore` で行う。`[why]` の `ignore = [ … ]` だけを書き直し (無ければ足し)、ほかの行・コメントは残す。
複数行に書いた配列は 1 行に書き直すので、**配列の中のコメントは消える** (閉じ括弧 `]` の後のコメントは残る)。
読めないファイルには書かない。

Python 3.11 以上は `tomllib` で読む。3.10 には `tomllib` が無いので、agentseats が自分で読む。読めるのは、
表の見出し、値が文字列か文字列の配列のキー (複数行・要素の間のコメント・末尾の `,` も)、コメントだけ。
3.10 ではそれ以外 (数値・インラインテーブル・複数行の文字列・引用符や `.` の付いたキー) は警告して、何も外さない。

## JSON 出力 (JSON output)

`agentseats --json` は 1 行で出す。整形すると:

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

| キー | 型 | 意味 |
|---|---|---|
| `seats` | 整数 | 空き席の数 (終了コードはこれで決まる) |
| `per_agent_bytes` | 整数 | 1 本の見込み (バイト) |
| `level` | 文字列 | `"green"`・`"yellow"`・`"red"` |
| `reasons` | 文字列の配列 | 満席の理由。赤の指標 1 つにつき 1 つ。`level` が `"red"` でなければ空 |
| `metrics` | オブジェクトの配列 | いつも 4 つ、この順: 空きメモリ・メモリの待ち・ディスク・熱 |
| `metrics[].name` | 文字列 | 表示名 |
| `metrics[].value` | 文字列 | 表示する値 |
| `metrics[].level` | 文字列か null | `"green"`・`"yellow"`・`"red"`。読めないときは `null` |
| `per_agent_sessions` | 整数 | `per_agent_bytes` の中央値に使ったセッションの数。既定の 0.5GB なら 0 |

変わらないと約束する範囲:

- **上のキー名と型、`level` と `metrics[].level` の値、`metrics` の並び。
  これを変えるときは版を上げる: 0.x の間は minor、1.0 からは major。**
- `name`・`value`・`reasons` は表示用の文字列で、v0 では日本語だけ。版を上げずに変わることがある (英語にするなど)。
  指標は `name` でなく `metrics` の中の位置で選ぶ。
- `agentseats why --json` と `agentseats ledger --json` は、v0 では約束の外で、変わることがある。

## ファイルとプライバシー (Files and privacy)

**agentseats は外部へ何も送らない。** 通信するコードもテレメトリも無く、ほかのプログラムも起動しない。
残すものはすべて下のファイルの中にある。

読むもの:

- `/proc`: `meminfo`・`pressure/memory`・`vmstat`・`sys/kernel/osrelease` (WSL の判別)・`uptime`、
  プロセスごとの `stat`・`status`・`cmdline`・`cgroup` と `cwd` のリンク。引数なしの `agentseats` は最初の 4 つだけで、プロセスは `why` と `record` が読む。
  `/proc/<pid>/environ` は読まない。
- `/sys`: `class/thermal/thermal_zone*/temp` と `devices/system/cpu/cpu*/thermal_throttle/*_throttle_count`。
- 作業ディレクトリ (WSL では `/mnt/c` も) の `statvfs`。`why` はさらに `~/.cache`・`~/.npm`・`~/work`・`/tmp` をたどってファイルの大きさを数える (中身は読まない)。
- 各プロセスの作業ディレクトリの `.git` (repo 名を決めるため。`why` と `record`)。
- 設定ファイル (`why` と `ignore`)。

書くもの:

| パス | 書くコマンド | 中身 |
|---|---|---|
| `~/.local/state/agentseats/ledger.sqlite` | `record` | コマンドの型、repo 名、ピークメモリ、動いていた秒数と終わった日時 (動いている間は pid と起動時刻も)。1 分ごとに空きメモリ・PSI・ディスクの空き・温度 |
| `~/.cache/agentseats/last.json` | `agentseats` | throttle のカウンタの前回値と、最後に増えた時刻 (カウンタのある PC だけ) |
| `~/.cache/agentseats/du.json` | `why` | 測ったディレクトリ (`~/.cache`・`~/.npm`・`~/work`・`/tmp`)、その大きさ、空き、測った時刻 |
| `~/.config/agentseats/config.toml` | `ignore add`・`ignore remove` | `why.ignore` の語 (叩いたときだけ) |

上の `~/.local/state`・`~/.cache`・`~/.config` は、`XDG_STATE_HOME`・`XDG_CACHE_HOME`・`XDG_CONFIG_HOME` が絶対パスで設定されていればそちらになる
(相対パスは無視する)。`AGENTSEATS_STATE_DIR` は `XDG_STATE_HOME` より優先。

台帳には、コマンドラインの全文・プロンプト・作業ディレクトリのフルパスは残さない。
`agentseats` と `ledger` は台帳を読み取り専用で開き、作ることもない。

読む環境変数:

| 変数 | 使い道 |
|---|---|
| `AGENTSEATS_STATE_DIR` | `ledger.sqlite` を置くディレクトリ。既定は `~/.local/state/agentseats`。`XDG_STATE_HOME` より優先 (systemd の timer には渡らない。「台帳の timer」の節) |
| `XDG_STATE_HOME` | 絶対パスなら、台帳を `~/.local/state/agentseats` の代わりに `$XDG_STATE_HOME/agentseats` に置く (timer にも要る。「台帳の timer」の節) |
| `XDG_CACHE_HOME` | 絶対パスなら、`last.json` と `du.json` を `~/.cache/agentseats` の代わりに `$XDG_CACHE_HOME/agentseats` に置く |
| `XDG_CONFIG_HOME` | 絶対パスなら、設定ファイルを `~/.config/agentseats/config.toml` の代わりに `$XDG_CONFIG_HOME/agentseats/config.toml` にする |
| `HOME` | 上のパスの `~` |

ほかの環境変数は読まない。

## 消し方 (Uninstall)

```sh
# timer を止めて unit を消す
systemctl --user disable --now agentseats-record.timer
rm ~/.config/systemd/user/agentseats-record.service ~/.config/systemd/user/agentseats-record.timer
systemctl --user daemon-reload

# コマンドを消す
pipx uninstall agentseats      # pip で入れたなら: pip uninstall agentseats

# 台帳とキャッシュを消す
rm -rf ~/.local/state/agentseats ~/.cache/agentseats
rm -rf ~/.config/agentseats    # 設定ファイルを作っていたなら (agentseats ignore add)

# man ページを入れていたなら消す
rm -f ~/.local/share/man/man1/agentseats.1
```

`AGENTSEATS_STATE_DIR` を設定していたなら、そのディレクトリも消す。
`XDG_STATE_HOME`・`XDG_CACHE_HOME`・`XDG_CONFIG_HOME` を設定していたなら、代わりにその下の `agentseats` を消す。
シェルの設定ファイルに `agentseats completion` を書いていたなら、その行も消す。

## 前の版に戻す (Rollback)

```sh
pipx install --force git+https://github.com/kenimo49/agentseats@<tag>
```

pip なら:

```sh
pip install --user --force-reinstall git+https://github.com/kenimo49/agentseats@<tag>
```

まだ版の tag は 1 つも無い。それまでは `<tag>` の代わりに commit のハッシュを使う。
