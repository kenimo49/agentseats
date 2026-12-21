import os

# XDG Base Directory の変数と、設定されていない・相対パスのときの既定
XDG_STATE_HOME = ("XDG_STATE_HOME", "~/.local/state")
XDG_CACHE_HOME = ("XDG_CACHE_HOME", "~/.cache")
XDG_CONFIG_HOME = ("XDG_CONFIG_HOME", "~/.config")


def state_dir():
    """台帳の置き場。AGENTSEATS_STATE_DIR が XDG_STATE_HOME より優先"""
    return os.environ.get("AGENTSEATS_STATE_DIR") or _xdg_dir(XDG_STATE_HOME)


def cache_dir():
    """last.json と du.json の置き場"""
    return _xdg_dir(XDG_CACHE_HOME)


def config_dir():
    """config.toml の置き場"""
    return _xdg_dir(XDG_CONFIG_HOME)


def _xdg_dir(xdg):
    # XDG の仕様どおり、相対パスは無効として既定を使う
    name, default = xdg
    base = os.environ.get(name, "")
    if not os.path.isabs(base):
        base = os.path.expanduser(default)
    return os.path.join(base, "agentseats")
