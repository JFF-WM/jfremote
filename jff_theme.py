"""The `theme { }` block of jff's config file, for the phone to draw itself in the PC's colours.

    theme {
        mode "dark"            // or "light"
        dark { base "#14171f"; accent "#6b9bf5" }
        light { accent "#2857bd" }
    }

Found and read the way jff does it: `$JFF_CONFIG`, else `config.kdl` in the jff config folder, with
every `include`. Only as much KDL as that takes is understood here, so no package is needed.
"""

import os
import re
from pathlib import Path

COLORS = (
    "base",
    "surface",
    "raised",
    "border",
    "text",
    "text-dim",
    "accent",
    "on-accent",
    "success",
    "warning",
    "error",
)
MAX_INCLUDE_DEPTH = 8
MAX_BYTES = 4 * 1024 * 1024

_TOKEN = re.compile(
    r"""
      (?P<space>(?:[^\S\n\r]|\ufeff|\\[^\S\n\r]*(?://[^\n]*)?\r?\n)+)
    | (?P<comment>//[^\n]*)
    | (?P<block>/\*)
    | (?P<skip>/-)
    | (?P<end>[\n\r;])
    | (?P<brace>[{}])
    | r?(?P<hashes>\#+)"(?P<raw>.*?)"(?P=hashes)
    | r"(?P<raw0>[^"]*)"
    | \"\"\"(?P<multi>.*?)\"\"\"
    | "(?P<string>(?:[^"\\]|\\.)*)"
    | (?P<word>[^\s{};"]+)
    """,
    re.VERBOSE | re.DOTALL,
)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "s": " ", "b": "\b", "f": "\f"}


class ThemeError(Exception):
    pass


def _unescape(text):
    text = re.sub(
        r"\\u\{([0-9a-fA-F]{1,6})\}",
        lambda m: chr(min(int(m[1], 16), 0x10FFFF)),
        text,
    )
    return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), text, flags=re.DOTALL)


def _tokens(text):
    at = 0
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            raise ThemeError(f"cannot read the file at character {at}")
        at = match.end()
        kind = match.lastgroup
        if kind == "block":  # block comments nest
            depth = 1
            while depth:
                mark = re.compile(r"/\*|\*/").search(text, at)
                if mark is None:
                    raise ThemeError("a comment is not closed")
                depth += 1 if mark[0] == "/*" else -1
                at = mark.end()
        elif kind in ("raw", "raw0", "multi"):
            yield "value", match[kind]
        elif kind == "hashes":  # lastgroup when the raw text itself is empty
            yield "value", match["raw"]
        elif kind == "string":
            yield "value", _unescape(match["string"])
        elif kind == "word":
            yield "value", match["word"]
        elif kind in ("end", "skip", "brace"):
            yield kind, match[0]


def parse(text):
    """`[(name, [arguments], [children]), ...]`. ThemeError when it is not KDL."""
    root = []
    open_nodes = [(root, False)]  # the lists being filled, and whether what fills them is dropped
    node = None
    skip_node = skip_next = False
    for kind, value in _tokens(text):
        if kind == "skip":
            if node is None:
                skip_node = True
            else:
                skip_next = True
        elif kind == "end":
            node, skip_next = None, False
        elif kind == "value":
            if node is None:
                node = (value, [], [])
                if not skip_node:
                    open_nodes[-1][0].append(node)
                skip_node = False
            elif skip_next:
                skip_next = False
            else:
                node[1].append(value)
        elif value == "{":
            if node is None:
                raise ThemeError("a block without a name")
            open_nodes.append(([] if skip_next else node[2], skip_next))
            node, skip_next = None, False
        else:
            open_nodes.pop()
            if not open_nodes:
                raise ThemeError("a } too many")
            node, skip_node, skip_next = None, False, False
    if len(open_nodes) != 1:
        raise ThemeError("a { is not closed")
    return root


def config_path():
    """Where jff looks for its config file."""
    path = os.environ.get("JFF_CONFIG")
    if path:
        return Path(path)
    base = os.environ.get("XDG_CONFIG_HOME") or ""
    base = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return base / "jff" / "config.kdl"


def _nodes(path, files, depth=0):
    if depth > MAX_INCLUDE_DEPTH or path in files:
        raise ThemeError(f"{path}: included too deep, or twice")
    files.append(path)
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ThemeError(f"{path} is too big")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ThemeError(f"{path}: {err}") from err
    found = []
    for node in parse(text):
        if node[0] == "include" and node[1]:
            target = Path(os.path.expanduser(node[1][0]))
            found += _nodes(path.parent / target, files, depth + 1)
        else:
            found.append(node)
    return found


def _color(text):
    """ "#rgb", "#rgba", "#rrggbb" or "#rrggbbaa" as "#rrggbb" (the app draws no see-through colours)."""
    match = re.fullmatch(r"#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", text)
    if match is None:
        return None
    digits = match[1]
    if len(digits) < 6:
        digits = "".join(c * 2 for c in digits)
    return "#" + digits[:6].lower()


def read(path=None):
    """`(theme, files)`: the theme, None when the config has none, and the files that were read.

    The theme is `{"mode": "dark", "dark": {"base": "#14171f", ...}, "light": {...}}`. A colour that is
    missing or is not one is left out, and the app uses its own there.
    """
    files = []
    path = Path(path or config_path())
    if not path.exists():
        return None, [path]
    blocks = [node for node in _nodes(path, files) if node[0] == "theme"]
    if not blocks:
        return None, files
    theme = {"mode": "dark", "dark": {}, "light": {}}
    for _, _, children in blocks:
        for name, args, colors in children:
            if name == "mode" and args and args[0] in ("dark", "light"):
                theme["mode"] = args[0]
            elif name in ("dark", "light"):
                for key, values, _ in colors:
                    color = _color(values[0]) if values else None
                    if key in COLORS and color:
                        theme[name][key] = color
    return theme, files


def _stamp(files):
    stamps = []
    for file in files:
        try:
            info = os.stat(file)
            stamps.append((str(file), info.st_mtime_ns, info.st_size))
        except OSError:
            stamps.append((str(file), None, None))
    return stamps


class ThemeWatch:
    """Tells when the theme is another one than last time."""

    def __init__(self, path=None):
        self._path = path
        self._stamp = None
        self._files = []
        self._told = False
        self._theme = None

    def poll(self):
        """`(changed, theme)` (blocking: run it in a thread). The first call counts as a change."""
        path = Path(self._path or config_path())
        if self._files and self._files[0] == path and _stamp(self._files) == self._stamp:
            return False, self._theme
        stamp_before = _stamp(self._files)
        try:
            theme, self._files = read(path)
            self._stamp = _stamp(self._files)
        except ThemeError as err:
            # half written, or a mistake: the colours stay until the file is good again
            if not self._told:
                print(f"theme: {err}")
            self._files, self._stamp = [], stamp_before
            theme = self._theme
        changed = not self._told or theme != self._theme
        self._told, self._theme = True, theme
        return changed, theme
