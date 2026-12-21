import contextlib
import os
import re
import stat
import string
import sys
import unicodedata

from agentseats.paths import config_dir

try:
    import tomllib
except ImportError:  # Python 3.10。_loads で読む
    tomllib = None

# 設定ファイルの名前。置き場は XDG_CONFIG_HOME (既定 ~/.config) の下の agentseats
CONFIG_NAME = "config.toml"
# ignore add が [why] を新しく足すときに添えるコメント
IGNORE_COMMENT = "# 候補に出さないもの。コマンドの型 (台帳と同じ正規化) か、cmdline の部分一致"
# _loads が読む書き方: 表の見出し ([why]・[a.b])、キー = 値 (キーは裸のものだけ)
_KEY = r"[A-Za-z0-9_-]+"
_HEADER = re.compile(rf"\[[ \t]*({_KEY}(?:[ \t]*\.[ \t]*{_KEY})*)[ \t]*\]")
_KEY_VALUE = re.compile(rf"({_KEY})[ \t]*=[ \t]*")
# 基本文字列 ("…") のエスケープと、\u・\U の後の 16 進の桁数
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_UNICODE_ESCAPES = {"u": 4, "U": 8}


class ConfigError(Exception):
    """設定ファイルを読めない・書き換えられない。メッセージは stderr の 1 行にそのまま出す"""


def config_path():
    return os.path.join(config_dir(), CONFIG_NAME)


def normalize_word(word):
    """why.ignore の語をそろえる: NFKC で全角の英数字・空白を半角にし、前後の空白を除く。大文字・小文字はそのまま"""
    return unicodedata.normalize("NFKC", word).strip()


def load_ignore(path=None):
    """why が使う why.ignore の語 (そろえて、空のものは捨てたもの)。ファイルが無ければ空で、警告も出さない。
    読めない・型が違うときは stderr に 1 行警告して空 (why は止めない)"""
    path = path or config_path()
    try:
        _, words = _read_ignore(path)
    except ConfigError as e:
        _warn(f"{e}。除外なしで続ける")
        return []
    return words


def ignore_words(path=None):
    """ignore list 用の why.ignore の語。読めない・型が違うときは ConfigError"""
    return _read_ignore(path or config_path())[1]


def add_ignore(word, path=None):
    """word をそろえて why.ignore に足す。(そろえた語, 足したか)。もうあれば書かない。
    ファイルが無ければ親ディレクトリごと作る。空の語・読めないファイルは ConfigError で、書かない"""
    path = path or config_path()
    word = _required(word)
    text, words = _read_ignore(path)
    if word in words:
        return word, False
    _write_ignore(path, text, words + [word])
    return word, True


def remove_ignore(word, path=None):
    """word をそろえて why.ignore から消す。(そろえた語, 消したか)。無ければ書かない"""
    path = path or config_path()
    word = _required(word)
    text, words = _read_ignore(path)
    if word not in words:
        return word, False
    _write_ignore(path, text, [w for w in words if w != word])
    return word, True


def _required(word):
    word = normalize_word(word)
    if not word:
        raise ConfigError("空の語は登録できない")
    return word


def _read_ignore(path):
    """(ファイルの中身, why.ignore の語)。無ければ ("", [])。空の要素は捨てて stderr に 1 行警告する。
    同じ語は 1 つにまとめる。読めない・型が違うときは ConfigError"""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
    except FileNotFoundError:
        return "", []
    except OSError as e:
        raise ConfigError(f"{path} を読めない ({e.strerror or e})") from e
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path} を読めない (UTF-8 でない)") from e
    try:
        data = _parse(text)
    except (ValueError, RecursionError) as e:
        # RecursionError は [[[[… と深く入れ子にした配列
        raise ConfigError(f"{path} を読めない ({e})") from e
    why = data.get("why", {})
    if not isinstance(why, dict):
        raise ConfigError(f"{path} の why が表でない")
    words = why.get("ignore", [])
    if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        raise ConfigError(f"{path} の why.ignore が文字列の配列でない")
    words = [normalize_word(w) for w in words]
    if "" in words:
        _warn(f"{path} の why.ignore の空の要素を捨てた")
    return text, list(dict.fromkeys(w for w in words if w))


def _write_ignore(path, text, words):
    """text の [why] の ignore = [ 〜 ] を 1 行に書き直して path に置く (無ければ足す)。ほかの行・コメントは残す。
    配列の中のコメントは消える。書き直したものを読み直して why.ignore のほかが変わっていたら、書かずに ConfigError"""
    spans = {}
    try:
        before = _loads(text, spans)
    except (ValueError, RecursionError) as e:
        raise ConfigError(f"{path} は書き換えられない書き方 ({e})") from e
    line = f"ignore = [{', '.join(_quote(w) for w in words)}]"
    if ("why", "ignore") in spans:
        start, end = spans[("why", "ignore")]
        new = text[:start] + line + text[end:]
    elif ("why",) in spans:
        # 見出しの行の次に足す
        _, end = spans[("why",)]
        newline = "" if text[:end].endswith("\n") else "\n"
        new = text[:end] + newline + line + "\n" + text[end:]
    else:
        gap = "" if not text else "\n" if text.endswith("\n") else "\n\n"
        new = f"{text}{gap}[why]\n{IGNORE_COMMENT}\n{line}\n"
    expected = dict(before)
    expected["why"] = {**before.get("why", {}), "ignore": words}
    try:
        written = _parse(new)
    except ValueError:
        written = None
    if written != expected:
        raise ConfigError(f"{path} は書き換えられない書き方")
    _save(path, new)


def _save(path, text):
    # 途中で止まっても壊れた中身を残さないよう、別名に書いてから置き換える。
    # シンボリックリンク (dotfiles) は辿って先を書き換え、元のファイルの権限は引き継ぐ
    target = os.path.realpath(path)
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        with contextlib.suppress(FileNotFoundError):
            os.chmod(tmp, stat.S_IMODE(os.stat(target).st_mode))
        os.replace(tmp, target)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise ConfigError(f"{path} に書けない ({e.strerror or e})") from e


def _quote(word):
    """TOML の基本文字列。" と \\ と制御文字 (タブを除く) はエスケープする"""
    out = []
    for c in word:
        if c in '"\\':
            out.append("\\" + c)
        elif (ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04X}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _parse(text):
    """3.11 以上は tomllib、3.10 は _loads。読めなければ ValueError (tomllib.TOMLDecodeError も ValueError)"""
    return tomllib.loads(text) if tomllib is not None else _loads(text)


def _loads(text, spans=None):
    """tomllib の無い 3.10 用の小さな読み取り。読むのは表の見出し・キー = 文字列か文字列の配列
    (複数行・要素の間のコメント・末尾の「,」も)・コメントだけで、ほかの書き方は ValueError。
    spans を渡すと、見出しは (始まり, 行の終わりの改行の次)、キー = 値 は (キーの始まり, 値の終わり) を、
    表のキーの並び (("why",)・("why", "ignore")) ごとに入れる"""
    data = {}
    table, path = data, ()
    headers = set()
    i = 0
    while True:
        i = _skip_blank(text, i)
        if i >= len(text):
            return data
        start = i
        if text.startswith("[", i):
            m = _HEADER.match(text, i)
            if text.startswith("[[", i) or not m:
                raise _error(text, i, "表の見出しを読めない")
            path = tuple(re.split(r"[ \t]*\.[ \t]*", m.group(1)))
            if path in headers:
                raise _error(text, i, f"[{m.group(1)}] が 2 回ある")
            headers.add(path)
            table = data
            for key in path:
                table = table.setdefault(key, {})
                if not isinstance(table, dict):
                    raise _error(text, i, f"{key} は表でない")
            i = _end_of_line(text, m.end())
            if spans is not None:
                spans[path] = (start, i)
            continue
        m = _KEY_VALUE.match(text, i)
        if not m:
            raise _error(text, i, "キー = 値 を読めない")
        key = m.group(1)
        if key in table:
            raise _error(text, i, f"{key} が 2 回ある")
        table[key], i = _value(text, m.end())
        if spans is not None:
            spans[path + (key,)] = (start, i)
        i = _end_of_line(text, i)


def _value(text, i):
    if text.startswith(('"""', "'''"), i):
        raise _error(text, i, "複数行の文字列は読めない")
    if text.startswith(('"', "'"), i):
        return _string(text, i)
    if text.startswith("[", i):
        return _array(text, i)
    raise _error(text, i, "値が文字列か文字列の配列でない")


def _array(text, i):
    items = []
    i += 1
    while True:
        i = _skip_blank(text, i)
        if i >= len(text):
            raise _error(text, i, "配列が ] で閉じていない")
        if text.startswith("]", i):
            return items, i + 1
        item, i = _value(text, i)
        items.append(item)
        i = _skip_blank(text, i)
        if text.startswith(",", i):
            i += 1
        elif not text.startswith("]", i):
            raise _error(text, i, "配列の要素の後に , か ] が無い")


def _string(text, i):
    quote = text[i]
    out = []
    i += 1
    while True:
        c = text[i:i + 1]
        if c in ("", "\n", "\r"):
            raise _error(text, i, "文字列が閉じていない")
        if c == quote:
            return "".join(out), i + 1
        if (ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F:
            raise _error(text, i, "文字列に制御文字がある")
        if c != "\\" or quote == "'":
            out.append(c)
            i += 1
            continue
        escape = text[i + 1:i + 2]
        if escape in _ESCAPES:
            out.append(_ESCAPES[escape])
            i += 2
            continue
        # \uXXXX と \UXXXXXXXX。Unicode のスカラー値 (サロゲートを除く) だけ
        size = _UNICODE_ESCAPES.get(escape, 0)
        digits = text[i + 2:i + 2 + size]
        code = int(digits, 16) if size and len(digits) == size and all(d in string.hexdigits for d in digits) else -1
        if not (0 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF):
            raise _error(text, i, "読めないエスケープ")
        out.append(chr(code))
        i += 2 + size


def _skip_blank(text, i):
    """空白・改行・コメントを飛ばす"""
    while i < len(text):
        if text[i] in " \t\n":
            i += 1
        elif text.startswith("\r\n", i):
            i += 2
        elif text[i] == "#":
            i = _end_of_comment(text, i)
        else:
            break
    return i


def _end_of_line(text, i):
    """値や見出しの後: 空白とコメントだけを許し、改行の次 (終わりならそこ) を返す"""
    while text.startswith((" ", "\t"), i):
        i += 1
    if text.startswith("#", i):
        i = _end_of_comment(text, i)
    if i >= len(text):
        return i
    if text.startswith("\n", i):
        return i + 1
    if text.startswith("\r\n", i):
        return i + 2
    raise _error(text, i, "行の終わりに余計なものがある")


def _end_of_comment(text, i):
    end = text.find("\n", i)
    if end < 0:
        return len(text)
    return end - 1 if text[end - 1] == "\r" else end


def _error(text, i, what):
    return ValueError(f"{text.count(chr(10), 0, i) + 1} 行目: {what}")


def _warn(message):
    print(f"agentseats: {message}", file=sys.stderr)
