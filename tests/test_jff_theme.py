"""Tests: the theme block of jff's config (jff_theme)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jff_theme as jt  # noqa: E402

THEME = """
theme {
    mode "dark"            // or "light"
    dark {
        base "#14171f"; surface "#1c1c23"; raised "#2a2b36"; border "#4a4c5c"
        text "#f2f2f7"; text-dim "#a3a3b2"
        accent "#6b9bf5"; on-accent "#0b1020"
        success "#73d98c"; warning "#fac24d"; error "#f07070"
    }
    light {
        base "#e9eaf0"; surface "#fafafc"
        accent "#2857bd"; on-accent "#ffffff"
    }
}
"""


def write(folder, text, name="config.kdl"):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_the_block_is_read(tmp_path):
    theme, _ = jt.read(write(tmp_path, THEME))
    assert theme["mode"] == "dark"
    assert set(theme["dark"]) == set(jt.COLORS)
    assert theme["dark"]["text-dim"] == "#a3a3b2"
    assert theme["light"] == {
        "base": "#e9eaf0",
        "surface": "#fafafc",
        "accent": "#2857bd",
        "on-accent": "#ffffff",
    }


def test_no_file_or_no_block_is_no_theme(tmp_path):
    assert jt.read(tmp_path / "none.kdl")[0] is None
    # another `theme`, inside a block, is not this one
    assert jt.read(write(tmp_path, 'cursor {\n theme "Adwaita"\n}\n'))[0] is None


def test_the_rest_of_a_config_does_not_get_in_the_way(tmp_path):
    text = (
        '/* a /* nested */ comment { */\nbinds {\n  "Super+{" { spawn "sh" "-c" "echo \\"}\\" // no" }\n'
        '  W-Return hotkey-overlay-title="T" { spawn r#"a "raw" { one"# ; }\n}\n'
        '/-theme { mode "light"; }\noutput "DP-1" \\\n   scale=1.5 // {\n' + THEME
    )
    theme, _ = jt.read(write(tmp_path, text))
    assert theme["mode"] == "dark"
    assert theme["dark"]["accent"] == "#6b9bf5"


def test_jffs_own_example_config_is_readable():
    example = Path(__file__).resolve().parents[2] / "jff" / "config.example"
    if not example.exists():
        pytest.skip("no jff next to jfremote")
    names = [node[0] for node in jt.parse(example.read_text())]
    assert len(names) > 5


def test_a_block_can_sit_in_an_included_file(tmp_path):
    write(tmp_path, THEME, "cfg/theme.kdl")
    main = write(tmp_path, 'include "./cfg/theme.kdl"\n')
    theme, files = jt.read(main)
    assert theme["mode"] == "dark"
    assert len(files) == 2


def test_colours_are_made_the_same_and_wrong_ones_left_out(tmp_path):
    text = 'theme { mode "blue"; dark { base "#ABC"; text "#11223344"; accent "red"; other "#123456"; error; }; }'
    theme, _ = jt.read(write(tmp_path, text))
    assert theme == {"mode": "dark", "dark": {"base": "#aabbcc", "text": "#112233"}, "light": {}}


def test_a_file_including_itself_is_an_error(tmp_path):
    path = write(tmp_path, 'include "config.kdl"\n')
    with pytest.raises(jt.ThemeError):
        jt.read(path)


def test_the_watch_tells_changes_and_keeps_the_colours_of_a_broken_file(tmp_path):
    path = write(tmp_path, THEME)
    watch = jt.ThemeWatch(path)
    assert watch.poll()[0]
    assert not watch.poll()[0]
    write(tmp_path, THEME + "\n// only a comment\n")
    assert not watch.poll()[0]
    write(tmp_path, "theme { dark {")
    changed, theme = watch.poll()
    assert not changed and theme["mode"] == "dark"
    write(tmp_path, THEME.replace('mode "dark"', 'mode "light"'))
    changed, theme = watch.poll()
    assert changed and theme["mode"] == "light"
    write(tmp_path, "")
    assert watch.poll() == (True, None)


def test_where_the_file_is_looked_for(monkeypatch):
    monkeypatch.setenv("JFF_CONFIG", "/x/a.kdl")
    assert jt.config_path() == Path("/x/a.kdl")
    monkeypatch.delenv("JFF_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/y")
    assert jt.config_path() == Path("/y/jff/config.kdl")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert jt.config_path() == Path.home() / ".config/jff/config.kdl"
