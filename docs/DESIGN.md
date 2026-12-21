# agentseats v0 設計

この文書は v0 で作るものだけを書く。

## v0 のゴール

作者の機械 (Linux、RAM 7.4GB) で 2〜3 週間使い、次の 2 つが当たるかを確かめる。

1. `agentseats` が返す「空き N 席」が、実際に Claude をもう 1 本足したときの体感と合う
2. 遅いときに `agentseats why` を叩けば、原因 (どのセッションの何か) が 1 画面で分かる

hook で止めるのは v1。v0 は **判定・名指し・記録** だけ。

## 対象

- Linux (主)。WSL2 は VM の中だけ見る (Windows 側は見ない)
- Python 3.10 以上、標準ライブラリだけ。読むのは `/proc` と `/sys` と `statvfs`
- root 不要

## コマンド

| コマンド | 出すもの | 終了コード |
|---|---|---|
| `agentseats` | 空き席の数、満席ならその理由 1 行、各指標 1 行ずつ | 0=空き2席以上 / 1=あと1席 / 2=満席 / 3=測れない・引数の誤り |
| `agentseats why` | Claude セッション単位の内訳 (子孫込み)、どのセッションにも属さない重いもの、止めると空く候補、ディスクの大物 | 0 |
| `agentseats ledger` | 台帳: コマンドの型 × repo ごとのピーク RSS (中央値・最大)・回数・最後に見た日 | 0 |
| `agentseats record` | 1 回だけサンプリングして台帳に書く (systemd --user timer から 10 秒ごとに呼ぶ) | 0 |
| `--json` | どのコマンドも機械向けに出せる (v1 の hook とステータスラインが使う) | |

`agentseats` (引数なし) は 50ms 以内。台帳は読むだけ。

## 席の数

```
空きメモリ = MemAvailable − 予備 (既定 0.5GB)
1 本の見込み = 台帳の「claude セッション合計 (子孫込み)」の中央値 (台帳が空なら 0.5GB)
席 = floor(空きメモリ ÷ 1 本の見込み)
```

次のどれかが赤なら、席の数にかかわらず **満席** にする。黄ならせいぜい「あと 1 席」に抑える。

| 指標 | 取り方 | 黄 | 赤 | 根拠 |
|---|---|---|---|---|
| メモリの待ち | `/proc/pressure/memory` some avg10 | ≥ 2% | ≥ 10% | 作者の機械 の 90 日 (9/22〜12/21): 5 分平均の p99 = 0.67%。12/4 (ベンチ 4 本並列で 3 倍遅くなった日) の最大 = 11.8% |
| 〃 (PSI が無いとき) | `/proc/vmstat` pswpin の 1 秒あたり | ≥ 200 | ≥ 1000 | 12/4 の最大 3,332 pages/s。PSI 無しの WSL (kernel 5.15) 用の代わり。**要較正** |
| ディスク | 作業ディレクトリの `statvfs` 空き。WSL では `/mnt/c` も見て小さいほう | < 20GB | < 10GB | 12/6 にディスク枯渇で停止。作者の機械 は 12/21 時点で残り 5.7GB = 赤 |
| 熱 | `thermal_throttle/*_throttle_count` の直近 5 分の増分。温度は表示だけ | 温度 ≥ 85℃ | 増分 > 0 | 12/4 08:00 に 92℃。throttle カウンタは今 0。WSL には無い → 「熱: 取れない」と出して判定から外す |

load average は使わない (swap 待ちのスレッドも数えて大きく出る)。swap の使用量も判定に使わない (12/21 は 4GB 使っていて PSI はほぼ 0)。

閾値は `~/.config/agentseats/config.toml` で上書きできるようにする (v0 は既定値で使い込み、合わなければ直す)。
いまの config.toml は why の除外 (`[why] ignore`) だけを読み、閾値の上書きはまだ無い。

## セッションの束ね方

1. `/proc/*/stat` から全プロセスの親子を作る
2. comm が `claude` か `claude-` で始まるもの (claude-latest 等。`claude.exe` は Chrome の native host なので含めない) を claude とし、**祖先に** claude がいないものを **セッションの根** とする (Bash ツールが `bash -c` を挟むので、`claude → bash → claude -p` は外側のセッションに入る)
3. 根から子孫を辿り、RSS を種類別に合計する。種類は上から順に決める:
   `self` (claude。cmdline にプロンプト全文を持つので cmdline より先) / `shell` (comm が bash・zsh・sh・dash。Bash ツールのラッパーは打った文を持つので cmdline を見ない) /
   cmdline で `chrome` / `test-app` (vitest・jest・playwright test・pytest、または argv の要素がちょうど playwright) / `devserver` (astro dev・astro preview・vite (vite preview も)・next dev・wrangler dev・npm run dev。語の単位で照合し vitest は拾わない。語はファイル名にし、`.js`・`.mjs`・`.cjs` を外す: `node .../astro.mjs preview` → astro preview) / `mcp` / `lsp` (tsserver 等) / `other`。
   `other` になったものは、いちばん近い祖先の `test-app`・`devserver`・`mcp`・`lsp`・`chrome` を継ぐ (shell は素通り、claude より上へは辿らない)。テスト対象として起動されたアプリを `test-app` に入れるため
4. どの根にも属さないプロセスは「セッション外」として、重い順に上位だけ出す
5. 自分自身 (agentseats のプロセス) と、それを起動したシェルは数えない (`pgrep -f` が自分に当たる事故の型、2026-11-02)

12/21 15:00 の 作者の機械 での試算 (このロジックの手書き版):

| セッション | 合計 | 内訳 |
|---|---|---|
| A (site) | 1,909MB | テスト用アプリ 791MB、Chrome ×7 518MB、claude 本体 359MB |
| B (blog) | 449MB | 本体 441MB、MCP ×7 8MB |
| C (blog) | 451MB | 本体 421MB、MCP ×8 20MB |
| D (`claude -p`、~) | 478MB | 本体 258MB、MCP ×7 221MB |

→ この PC では **セッション 1 本 ≒ 0.45GB が基本、Chrome やテストを抱えると 2GB 近く**。MCP の複製は 1 本あたり最大 0.2GB 程度。
台帳は「セッション合計」と「子のコマンド別」の両方を持つ必要がある。

## 「止めると空く候補」の型 (why が名指しするもの)

| 型 | 判定 | 出し方 |
|---|---|---|
| 同じ repo で devserver が 2 本以上 | cwd の git root (パスで見る。worktree は別) が同じ devserver | 「~/repos/site で開発サーバが 2 本 (pid 120 :4321、pid 301 :4322)」 |
| 長時間開きっぱなしの Chrome | chrome 系の子孫で起動から 6 時間以上 (本体の starttime と `/proc/uptime`) | セッションと合計 MB |
| 親が死んだ子 | 親 (shell は素通り) が PID 1 / systemd --user になった devserver・mcp・chrome。cgroup が `….service` のもの (systemd のサービスとその子) と `chrome_crashpad` は意図した常駐なので除く | 「孤児 (親が PID 1)」として出す |
| 作業ディレクトリが消えた子 | `/proc/<pid>/cwd` の readlink が ` (deleted)` で終わる devserver・mcp・chrome・test-app (消した worktree で動き続けているもの)。セッションの中も外も見る。除くものは上と同じ | 「孤児 (作業ディレクトリが消えている)」として出す。親も死んでいれば「孤児 (親が PID 1・作業ディレクトリが消えている)」 |
| セッションごとの MCP 複製 | 同じ MCP (argv が完全に一致) が 2 セッション以上に | 本数 × MB |
| 置き去り | 親 (shell は素通り) が PID 1 / systemd --user の頂点で、起動から 1 時間以上 (頂点の starttime と `/proc/uptime`)、木の合計 (RSS + swap) が 100MB 以上 (`LEFTOVER_SECONDS`・`LEFTOVER_BYTES`)。種類は問わない (テストが起動して残ったアプリは other になる)。木は頂点から下の子孫を種類を問わず数え、Claude セッション (根の claude とその子孫) は頂点にも合計にも入れない。cgroup が `….scope` (`init.scope` を除く) のものだけ: systemd の無い WSL・コンテナでは unit 名が付かず、常駐させたデーモンと見分けられないので出さない (セッション外の上位 5 には出る)。`….service` と `chrome_crashpad` は除く。孤児・6 時間以上の Chrome・開発サーバの重複に当たる頂点はその型の 1 行だけにし、ほかの型で出た木は置き去りの合計から引く | 「置き去り: npm run preview → zenn preview (pid N、起動から X 時間、親なし)」。いちばん重いのが子孫なら、そのコマンドの型を「→」で添える。`--json` の `type` は `leftover` |
| ディスクの大物 | `~/.cache` `~/.npm` `~/work` `/tmp` (worktree の数は v0 では出さない) | 大きい順。du は重いので `why` のときだけ、ディレクトリごとに 10 秒で打ち切り (「X GB 以上 (打ち切り)」)。結果は `~/.cache/agentseats/du.json` に 1 時間キャッシュし、その間に空きが 1GB 以上増えたら (掃除したら) 測り直す |

本数は **種類の木の頂点** で数える。頂点 = 親 (shell は素通り) が同じ種類でないプロセス。
`npm run dev → sh → node astro dev → esbuild` や Chrome の本体と renderer は 1 本で、MB は木の合計、判定 (重複・6 時間・孤児・複製) も頂点で行う。
セッション外の上位 5 も同じ木ごとに合計してプロセス数を添える (other は 1 プロセスずつ)。
置き去りだけは、頂点から下を種類を問わず 1 本の木として数える (`sh -c uv run …` → `uv run` → `notesapp` は `uv run` が頂点で、MB は notesapp 込み)。
同じ頂点が複数の型に当たるとき (孤児で、同じ repo の開発サーバの 2 本目でもある等) は 1 行にまとめ、理由を「・」でつなぐ (MB は木を 1 回ずつ数える。`--json` の `type` は `orphan+devserver-duplicate` のように「+」でつなぐ)。

why の重さは RSS + VmSwap (`/proc/<pid>/status`)。セッションの合計・種類別・セッション外の上位・候補の並び順すべてこの値で決め、swap があるときだけ「XMB (うち swap YMB)」と出す。
swap に追い出された止め忘れ (12/21: テスト後に 11 時間残った notesapp が RSS 0.8MB / VmSwap 726MB) は RSS だけでは見えない。
`--json` の `rss`・`total_rss` は RSS のままで、`swap_bytes` を別に持つ。台帳のピークは RSS のまま。
セッションの行の repo 名は台帳と同じ (worktree は本体の repo 名)。

意図して動かしているもの (常駐させた preview など) は、`config.toml` の `[why] ignore` に書くと候補から外す。
12/22 に 本の原稿の repo で動かしている `zenn preview` が置き去りに出た (親のシェルが先に終わっていたので、止め忘れと見分けられない) ため。
語はコマンドの型 (台帳と同じ正規化) か cmdline の部分一致で照合する (claude は型 = comm だけ、shell は cmdline も見る。大文字・小文字は区別し、語は NFKC と前後の空白除きでそろえる)。
当たったプロセスとその子孫だけを候補の判定の前に取り除き、置き去りの大きさと重複の本数は残りで測り直す
(木ごと消すと、同じ tmux の別のペインの止め忘れまで見えなくなる)。
セッションの内訳とセッション外の上位からは外さない (重さは見えたまま)。
「除外 N 本」は、ignore が無ければ出ていた候補の行のうち、頂点が 1 つも残らなかった行の数。
読めない・型が違う config.toml は、why を止めずに stderr に 1 行警告して除外なしで続ける。
3.10 には tomllib が無いので、表の見出し・文字列 (の配列)・コメントだけを読む小さな読み取りで代える。
登録は `agentseats ignore add/remove/list` で行い、`ignore = [ … ]` だけを 1 行に書き直す (skill や人が toml を手で書き換えなくて済むように)。

v0 は **候補を出すだけで、kill はしない**。

## 台帳

- 場所: `~/.local/state/agentseats/ledger.sqlite`
- `record` が 10 秒ごとに全プロセスをなめ、セッションの根・cwd の git root・正規化したコマンドごとに、プロセスの寿命の間のピーク RSS を更新する
- コマンドの正規化: 実行ファイルの basename + 最初のサブコマンド (先頭が `-` でない語、パスはファイル名だけ)。引数の値・ポートは落とす
  (`node .../astro dev --port 4321` → `astro dev`、`python3 bench/run.py --config a.yaml` → `python3 run.py`、`npx vite` → `vite`)。
  起動役 (node・npx・bunx・pnpx) は飛ばす。claude 系は comm だけ (cmdline にプロンプト全文を持つ)。
  サブコマンドの候補が空白・改行を含むか 64 文字を超えるなら捨てる (`bash -c '…'` → `bash`)
- repo は cwd の git root の名前。git worktree は commondir を辿って本体の repo 名にする。プロセスを初めて見たときに決める
- プロセスが消えたら 1 行確定 (型, repo, ピーク RSS, 生きていた秒数, 終了日時)
- 30 日より古い行は集計だけ残して消す
- PSI・空きメモリ・ディスク・温度も 1 分ごとに 1 行残す (`why --since 30m` 用。Prometheus が無い環境でも後追いできるように)

## WSL

- PSI が無い (kernel 5.15、`CONFIG_PSI is not set`) → pswpin の増え方で代わりに判定し、出力に「PSI なし。`wsl --update` で 6.x にすると精度が上がる」
- `/` の df は仮想ディスクの上限なので使わない。vhdx の置き場 (通常 `/mnt/c`) の空きを見る
- 温度・throttle は取れない → 表示を「取れない」にし、判定から外す
- 判定は WSL の VM の中だけ。Windows 側 (ブラウザ等) が詰まっていても見えないことを `--verbose` で明記

## Claude Code 本体との関係

本体 (v2.1.304〜) にも `CLAUDE_CODE_WARN_MEMORY_FREE_GIB` (空きメモリ警告)、`CLAUDE_CODE_TOOL_MEMORY_LIMIT` (セッション 1 本の中のコマンドに cgroup 上限) がある。
agentseats はこれと競らず、**セッションをまたいだ PC 全体** を見る。v1 以降で「台帳から見て `TOOL_MEMORY_LIMIT` はいくつが妥当か」を出す (`agentseats suggest-env`)。

## v0 の作業 (issue に切る単位)

1. 指標の読み取り: MemAvailable / PSI / pswpin / statvfs / thermal / throttle を 1 回読む関数。WSL の判別と分岐込み。テストは `/proc` の固定ファイル (fixtures) で
2. `agentseats` 本体: 席の数と判定、終了コード、`--json`
3. プロセス木とセッションの束ね: 種類の分類、自分を除く。fixtures は 12/21 の実データを匿名化して作る
4. `agentseats why`: 束ねた結果と「止めると空く候補」の型
5. 台帳: `record`、SQLite、正規化、`ledger` 表示、systemd --user の timer 例
6. 作者の機械 に入れて使い始める (README に入れ方)

## 確かめること (v0 を使いながら)

- 「空き N 席」と体感のずれ。ずれたら 1 本の見込み (中央値) か予備を直す
- PSI 10% の赤が早すぎ/遅すぎないか。12/4 級は赤、普段 (p99 0.67%) は緑になるはず
- `record` 自体の重さ (10 秒ごとに `/proc` 全走査。目標は CPU 1% 未満)
