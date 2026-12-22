# agentseats

[![test](https://github.com/kenimo49/agentseats/actions/workflows/test.yml/badge.svg)](https://github.com/kenimo49/agentseats/actions/workflows/test.yml)

この Linux / WSL2 マシンに、Claude Code などのコーディングエージェントを「あと何本座らせられるか」。`agentseats` が 1 行で答え、`agentseats why` がメモリを使っているものを名指しする。

![メモリのベンチに座るエージェントと空き席](images/hero.jpg)

```
$ agentseats
満席: ディスク 残り 3.2GB (< 10GB)
空きメモリ: 2.9GB (緑)
メモリの待ち: PSI 0.0% (緑)
ディスク: 残り 3.2GB (赤)
熱: 61℃・throttle なし (緑)
```

メモリは空いている (緑) が、ディスクの残りが 3.2GB なので満席。
空きがあるときは 1 行目が `空き 2 席 (1 本 ≒ 0.9GB の見込み)` になる。

<details><summary>実機での実行の録画 (vhs)</summary>

![実機での agentseats、echo $?、--json](images/demo.gif)

</details>

状態: v0 (0.0.1)。[PyPI](https://pypi.org/project/agentseats/) で配布している。English: [README.md](../README.md)

紹介ページ: [kenimoto.dev/ja/products/agentseats/](https://kenimoto.dev/ja/products/agentseats/) (日本語 / English / Português / Español)

## なぜ

1 台でエージェントを何本か並べると、セッションごとに MCP サーバ・テスト・ブラウザ・開発サーバが立ち、セッションが終わっても残るものがある。
swap が始まると全部が一度に遅くなり、どのセッションのせいかが分からない。

agentseats がすることは 3 つ。

- **判定**: 空きメモリ・メモリの待ち (PSI)・ディスク・熱から空き席を出す。終了コードでスクリプトや hook から使える
- **名指し**: `agentseats why` が全プロセスを起動元の Claude セッションごとに束ね、止めると空く候補 (同じ repo の開発サーバ 2 本・開きっぱなしの Chrome・孤児・置き去り・セッションごとに複製された MCP) を出す
- **学習**: 任意の timer が、この機械でエージェント 1 本が実際にどれだけ使うかを記録し、席の数をその実測で数える

読むだけで、プロセスを止めない。どこにも送らない。

## 入れ方

```sh
pipx install agentseats
agentseats --version
```

Linux (主) か WSL2、Python 3.10 以上、root 不要、依存なし。`pip install --user agentseats` でもよい。
シェル補完・man ページ・WSL の細かい点は [リファレンス](REFERENCE.ja.md#入れ方-install)。

エージェント 1 本の実際の大きさを覚えさせるなら、台帳の timer (systemd `--user`、10 秒ごと) も入れる。

```sh
git clone https://github.com/kenimo49/agentseats
mkdir -p ~/.config/systemd/user
cp agentseats/contrib/systemd/agentseats-record.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentseats-record.timer
```

timer が無いと、1 本 0.5GB と見込む。

## コマンド

| コマンド | 出すもの |
|---|---|
| `agentseats` | 空き席の数と、指標ごとの緑・黄・赤 |
| `agentseats why` | Claude セッションごとの内訳、セッション外の重いもの、止めると空く候補、ディスクの大物 |
| `agentseats ignore add\|remove\|list <語>` | わざと動かしているものを `why` の候補から外す |
| `agentseats ledger` | timer が貯めた、コマンドの型 × repo ごとのピークメモリ |
| `agentseats record` | 1 回だけサンプリングして台帳に書く (timer が呼ぶ) |
| `agentseats completion bash\|zsh\|fish` | シェル補完のスクリプト |
| `--json` | どれも JSON で |

`agentseats why` の例 (一部を省略):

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

各行・オプション・ファイルの説明は [リファレンス](REFERENCE.ja.md#使い方-usage) と `man agentseats`。

## 終了コード

| コード | 意味 |
|---|---|
| 0 | 空き 2 席以上 |
| 1 | あと 1 席 (どれかの指標が黄のときも最大これ) |
| 2 | 満席 |
| 3 | 測れない・引数の誤り |

満席のときにエージェントを足さないスクリプト・hook の例:

```sh
agentseats >/dev/null
if [ $? -eq 2 ]; then echo "agentseats: 満席なので起動しない" >&2; exit 1; fi
```

agentseats が無い・測れないときは止めずに進む (fail open)。

## 判定のしかた

```
席 = floor((MemAvailable − 0.5GB) ÷ 1 本の見込み)
```

`1 本の見込み` は台帳にある過去の Claude セッション (起動したものすべて込み) のうち、5 分 (300 秒) 以上生きたもののピークの中央値。3 本貯まるまでは 0.5GB。
一瞬で終わる `claude -p` などの短いものは外す。
そのうえで、赤がひとつでもあれば満席、黄があればせいぜい 1 席。

| 指標 | 黄 | 赤 |
|---|---|---|
| メモリの待ち (PSI `some avg10`) | ≥ 2% | ≥ 10% |
| 実行した場所のディスクの空き | < 20GB | < 10GB |
| 熱 | ≥ 85℃ | 直近 5 分に CPU の throttle |

閾値・WSL での代わり (PSI なし)・JSON の形は [リファレンス](REFERENCE.ja.md#判定のしかた-how-it-decides)。

## 速さと重さ

作者の機械 (Linux、8 コア、RAM 7.6GB、Python 3.10) で測った値。

| | 時間 |
|---|---|
| `agentseats` (Python の起動込み) | 38ms |
| `agentseats why` (ディレクトリの大きさがキャッシュ済み) | 60ms |
| `agentseats why` (初回。ディレクトリの大きさを測る。1 時間キャッシュ) | 約 10 秒 |
| `agentseats record` (timer、10 秒ごと) | 1 回あたり CPU 約 60ms、1 コアの 0.6% |

## プライバシー

ネットワークのコードもテレメトリも無い。読むのは `/proc`・`/sys`・ファイルの大きさで、`/proc/<pid>/environ` は読まない。
台帳に残すのはコマンドの型と repo 名で、コマンドライン全文やプロンプトは残さない。
読み書きするもの: [ファイルとプライバシー](REFERENCE.ja.md#ファイルとプライバシー-files-and-privacy)。消し方: [消し方](REFERENCE.ja.md#消し方-uninstall)。

## 文書

- [リファレンス](REFERENCE.ja.md): コマンド・出力の語・閾値・ファイル・環境変数のすべて
- [`man agentseats`](../contrib/man/agentseats.1)
- [設計メモ](DESIGN.md) (v0 に無い計画も含む)
- [CHANGELOG](../CHANGELOG.md)
- Claude Code 向け: [`.claude/skills/agentseats/SKILL.md`](../.claude/skills/agentseats/SKILL.md)。いつ席を確かめるか、`ignore` に足す前に人に確かめること、を書いてある

## 貢献・セキュリティ・ライセンス

- バグ・要望: [GitHub issues](https://github.com/kenimo49/agentseats/issues)。貢献のしかた: [CONTRIBUTING.md](../CONTRIBUTING.md)、[行動規範](../CODE_OF_CONDUCT.md)
- セキュリティの問題: [SECURITY.md](../SECURITY.md) (非公開で報告してください)
- ライセンス: [MIT](../LICENSE)

Made by [kenimo49](https://github.com/kenimo49) / Propel-Lab LLC.
