"""Tests: the games installed on the PC (game_library), over a made-up home folder."""

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

vdf = pytest.importorskip("vdf")
yaml = pytest.importorskip("yaml")

import jfremote_security as security  # noqa: E402
from game_library import GameLibrary, Scanner, desktop_games, same_name  # noqa: E402

JPEG, PNG = b"\xff\xd8\xff\xe0 jpeg", b"\x89PNG png"


def put(path, content=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        content = json.dumps(content)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def manifest(library, app, name, flags=4):
    state = {"appid": str(app), "name": name, "StateFlags": str(flags)}
    put(library / f"steamapps/appmanifest_{app}.acf", vdf.dumps({"AppState": state}))


@pytest.fixture
def home(tmp_path):
    return tmp_path


def scan(home, name, have=lambda program: True):
    return {game.name: game for game in getattr(Scanner(home, have), name)()}


def test_steam(home):
    root, other = home / ".local/share/Steam", home / "disk"
    (home / ".steam").mkdir()
    folders = {"0": {"path": str(root)}, "1": {"path": str(other)}, "2": {"path": "/gone"}}
    put(root / "steamapps/libraryfolders.vdf", vdf.dumps({"libraryfolders": folders}))
    os.symlink(root, home / ".steam/steam")  # the same Steam, not a second one
    manifest(root, 10, "Ori")
    manifest(other, 20, "Silksong", 6)
    manifest(root, 30, "Half downloaded", 1026)
    manifest(root, 40, "Proton 9.0")
    manifest(root, 50, "Protonwar")
    put(root / "steamapps/appmanifest_60.acf", '"AppState" { "appid" "60')
    apps = {"10": {"LastPlayed": "1700000000", "Playtime": "90"}, "20": {"LastPlayed": "86400"}}
    config = {"UserLocalConfigStore": {"Software": {"Valve": {"Steam": {"apps": apps}}}}}
    user = root / "userdata/77/config"
    put(user / "localconfig.vdf", vdf.dumps(config))
    ori = put(root / "appcache/librarycache/10/abc/library_600x900.jpg", JPEG)
    mine = put(user / "grid/20p.png", PNG)
    put(root / "appcache/librarycache/20_library_600x900.jpg", JPEG)
    shortcuts = {
        "0": {"appid": -5, "AppName": "Old Game", "Exe": '"/g/old.exe"', "LastPlayTime": 9},
        "1": {"appid": 7, "appname": "Hidden", "IsHidden": 1},
        "2": {"appid": 8, "appname": "Heroic Games Launcher"},
        "3": {"appid": 9, "appname": "Twice", "exe": "lutris", "LaunchOptions": "lutris:rungameid/1"},
    }
    put(user / "shortcuts.vdf", vdf.binary_dumps({"shortcuts": shortcuts}))

    games = scan(home, "steam")
    assert set(games) == {"Ori", "Silksong", "Protonwar", "Old Game"}
    assert games["Ori"].command == ["steam", "steam://rungameid/10"]
    assert (games["Ori"].last_played, games["Ori"].minutes) == (1700000000, 90)
    assert games["Silksong"].last_played == 0
    assert games["Ori"].cover == ori and games["Silksong"].cover == mine
    assert games["Old Game"].command[1] == f"steam://rungameid/{(2**32 - 5) << 32 | 0x02000000}"


def test_steam_from_flathub(home):
    manifest(home / ".var/app/com.valvesoftware.Steam/data/Steam", 10, "Ori")
    game = scan(home, "steam")["Ori"]
    assert game.command == ["flatpak", "run", "com.valvesoftware.Steam", "steam://rungameid/10"]


def test_heroic(home):
    root = home / ".config/heroic"
    art = "https://cdn.example/cover.jpg"
    epic = {"app_name": "Fox/1", "title": "Foxes", "runner": "legendary", "is_installed": True}
    dlc = epic | {"app_name": "Dlc", "title": "More foxes", "install": {"is_dlc": True}}
    away = epic | {"app_name": "No", "title": "Not installed", "is_installed": False}
    put(root / "store_cache/legendary_library.json", {"library": [epic | {"art_square": art}, dlc, away]})
    gog = [{"app_name": str(n), "title": f"GOG {n}", "runner": "gog"} for n in (1, 2, 3)]
    put(root / "store_cache/gog_library.json", {"games": gog})
    installed = [{"appName": "1"}, {"appName": "2", "is_dlc": True}]
    put(root / "gog_store/installed.json", {"installed": installed})
    put(root / "store_cache/nile_library.json", "{ broken")
    put(root / "sideload_apps/library.json", {"games": [{"app_name": "x", "title": "Mine", "is_installed": True}]})
    times = {"Fox/1": {"lastPlayed": "2026-12-25T10:00:00.000Z", "totalPlayed": 61}}
    put(root / "store/timestamp.json", times)
    name = hashlib.sha256((art + "?h=400&resize=1&w=300").encode()).hexdigest()
    cover = put(root / "images-cache" / name, JPEG)

    games = scan(home, "heroic")
    assert {n: g.store for n, g in games.items()} == {"Foxes": "Epic", "GOG 1": "GOG", "Mine": "Heroic"}
    foxes = games["Foxes"]
    assert foxes.command == ["heroic", "--no-gui", "heroic://launch?appName=Fox%2F1&runner=legendary"]
    assert (foxes.last_played, foxes.minutes, foxes.cover) == (1798192800, 61, cover)
    assert scan(home, "heroic", lambda program: False)["Mine"].command[0] == "xdg-open"


def test_lutris(home):
    root = home / ".local/share/lutris"
    root.mkdir(parents=True)
    db = sqlite3.connect(root / "pga.db")
    db.execute(
        "CREATE TABLE games (id INTEGER, name TEXT, slug TEXT, runner TEXT, installed INTEGER,"
        " lastplayed INTEGER, playtime REAL)"
    )
    for row in (
        (1, "Quake", "quake", "wine", 1, 1700000000, 1.5),
        (2, "Ori", "ori", "steam", 1, 0, None),
        (3, "Gone", "gone", "wine", 0, 0, 0),
    ):
        db.execute("INSERT INTO games VALUES (?, ?, ?, ?, ?, ?, ?)", row)
    db.commit()
    db.close()
    cover = put(home / ".cache/lutris/coverart/quake.jpg", JPEG)
    games = scan(home, "lutris")
    assert set(games) == {"Quake"}
    quake = games["Quake"]
    assert quake.command == ["lutris", "lutris:rungameid/1"]
    assert (quake.last_played, quake.minutes, quake.cover) == (1700000000, 90, cover)


def test_bottles(home):
    root = home / ".var/app/com.usebottles.bottles/data/bottles"
    cover = put(root / "bottles/Games/grids/a.png", PNG)
    entry = {"id": "12", "name": "Diablo", "bottle": {"name": "Games", "path": "Games"}, "thumbnail": "grid:a.png"}
    library = {
        "u1": entry,
        "u2": entry | {"id": "13", "name": "Deleted", "bottle": {"name": "Gone", "path": "Gone"}},
        "u3": entry | {"id": "14", "name": "By Steam", "steam": True},
        "u4": None,
    }
    put(root / "library.yml", yaml.safe_dump(library))
    games = scan(home, "bottles")
    assert set(games) == {"Diablo"}
    assert games["Diablo"].cover == cover
    assert games["Diablo"].command[-5:] == ["run", "-b", "Games", "--program-id", "12"]


def test_faugus_and_epic(home):
    played = home / "games/rayman"
    played.mkdir(parents=True)
    listed = [
        {"gameid": "rayman", "title": "Rayman", "path": str(played / "r.exe")},
        {"gameid": "h", "title": "Hidden", "hidden": True},
        {"gameid": "s", "title": "Steam's", "runner": "Steam"},
        "junk",
    ]
    put(home / ".local/share/faugus-launcher/games.json", listed)
    rayman = scan(home, "faugus")["Rayman"]
    assert rayman.command == ["faugus-launcher", "--game", "rayman"] and rayman.folder == str(played)
    assert len(scan(home, "faugus")) == 1

    root = home / ".local/share/com.epicgames.eglv2"
    line = {"installationId": "a", "complete": True, "namespace": "ns", "itemId": "it", "artifactId": "art", "platform": "Windows"}
    lines = [line, line | {"installationId": "b", "itemId": "b"}, {"installationId": "b", "deleted": True}]
    put(root / "installations.jsonl", "\n".join(["{cut", *map(json.dumps, lines)]))
    item = {"title": "Alan", "releaseInfo": [{"appId": "Al an", "platform": ["Windows"]}]}
    put(root / "cache/prod/catalog-cache.json", {"items": {"it": {"item": item}}})
    games = scan(home, "epic")
    assert set(games) == {"Alan"}
    assert "apps/ns%3Ait%3AAl%20an?" in games["Alan"].command[1]


class App:
    def __init__(self, number, name, kinds="Game;", line="game", show=True, icon=None):
        self.icon = icon
        self.values = (number, name, kinds, line, show)

    get_id = lambda self: self.values[0]  # noqa: E731
    get_name = lambda self: self.values[1]  # noqa: E731
    get_categories = lambda self: self.values[2]  # noqa: E731
    get_commandline = lambda self: self.values[3]  # noqa: E731
    should_show = lambda self: self.values[4]  # noqa: E731

    def get_icon(self):
        return self.icon


class Icon:
    def get_names(self):
        return ["super tux", "tux"]


def test_applications_that_are_games():
    apps = [
        App("org.supertuxkart.desktop", "SuperTuxKart", icon=Icon()),
        App("steam.desktop", "Steam"),
        App("Ori.desktop", "ORI!", line="ori"),
        App("x.desktop", "Dota 2", line="steam steam://rungameid/570"),
        App("protonup.desktop", "ProtonUp-Qt", "Utility;Game;"),
        App("io.github.benjamimgois.goverlay.desktop", "Goverlay"),
        App("com.vysp3r.ProtonPlus.desktop", "ProtonPlus"),
        App("gimp.desktop", "GIMP", "Graphics;"),
        App("hidden.desktop", "Hidden", show=False),
    ]
    games = desktop_games(apps, {same_name("Ori")})
    assert [game.command for game in games] == [["gtk-launch", "org.supertuxkart"]]
    assert games[0].to_json()["icon"] == "/app_icon/super%20tux"


def test_the_library(home, capsys):
    root = home / ".local/share/Steam"
    manifest(root, 10, "Ori")
    put(root / "appcache/librarycache/10/library_600x900.jpg", JPEG)
    manifest(root, 11, "Not a picture")
    put(root / "appcache/librarycache/11/library_600x900.jpg", b"password=1")
    put(home / ".local/share/lutris/pga.db", b"not a database, only its games are lost")
    library = GameLibrary(Scanner(home), lambda: [App("tux.desktop", "Tux")])
    ori = Scanner(home).steam()[0].to_json()
    data, kind = library.cover(ori["id"])  # also before the list was ever asked for
    assert (data, kind) == (JPEG, "image/jpeg")
    listed = [game.to_json() for game in library.games()]
    assert [game["name"] for game in listed] == ["Not a picture", "Ori", "Tux"]
    assert listed[1]["cover"] == f"/api/games/{listed[1]['id']}/cover"
    assert library.cover(listed[0]["id"]) is None and library.cover("nothing") is None
    assert "lutris" in capsys.readouterr().out
    assert GameLibrary(Scanner(home / "empty")).games() == []


def test_a_phone_needs_the_menu_for_it():
    assert security.needs_menu("/api/games") and security.needs_menu("/api/games/1/cover")
