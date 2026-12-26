"""The games installed on this PC, whatever they came with.

Reads what Steam (and the games added to it by hand), Heroic, Lutris, Bottles, Faugus and the Epic
launcher keep on disk, native or from Flathub, and the applications that call themselves games. No
launcher has to run for it, and one with files that cannot be read costs only its own games.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

COVER_MAX_BYTES = 12 * 1024 * 1024
IMAGES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"RIFF": "image/webp"}

# what Steam installs next to the games
STEAM_TOOLS = re.compile(
    r"proton\b|steam linux runtime|steamworks common|steamvr$|steam controller|"
    r"(easyanticheat|battleye) runtime",
    re.IGNORECASE,
)
# an application that only opens a game of a launcher read here, and the launchers themselves
LAUNCHER_LINKS = re.compile(
    r"steam://|\blutris:|heroic://|bottles-cli|faugus-(launcher|run)|com\.epicgames\.launcher://"
)
LAUNCHERS = re.compile(
    r"^(steam|lutris|heroic|bottles|faugus|epic-games)|"
    r"com\.valvesoftware\.steam|net\.lutris\.|com\.heroicgameslauncher\.|com\.usebottles\.|faugus-launcher",
    re.IGNORECASE,
)

# helpers for games that say they are one
TOOLS = re.compile(
    r"goverlay|protonplus|protonup|protontricks|winetricks|mangohud|mangojuice|gamescope|vkbasalt|"
    r"gamemode|steamtinkerlaunch|boilr|antimicrox|sc-controller|piper$",
    re.IGNORECASE,
)


@dataclass
class Game:
    key: str  # what the launcher calls it, with the launcher in front
    name: str
    store: str
    command: list
    cover: Path | None = None
    cover_url: str | None = None  # when the PC has no picture of it
    icon: str | None = None  # an application's, by name
    last_played: int = 0  # seconds since 1970, 0 for never or not known
    minutes: int = 0
    steam_id: str | None = None  # its windows are named steam_app_<this>
    folder: str | None = None  # to start it in

    @property
    def id(self):
        """Stable, and safe in a URL."""
        return hashlib.sha256(self.key.encode()).hexdigest()[:16]

    def to_json(self):
        cover = f"/api/games/{self.id}/cover" if self.cover else self.cover_url
        return {
            "id": self.id,
            "name": self.name,
            "store": self.store,
            "cover": cover,
            "icon": f"/app_icon/{quote(self.icon, safe='')}" if self.icon else None,
            "last_played": self.last_played,
            "minutes": self.minutes,
        }


def _number(value):
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _file(*parts):
    """The path when there is such a file."""
    path = Path(*parts)
    return path if path.is_file() else None


def _https(url):
    url = _text(url)
    return url if url.startswith("https://") else None


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Scanner:
    """Every launcher below `home`. `have` says whether a program is installed."""

    def __init__(self, home=None, have=shutil.which):
        self.home = Path(home or Path.home())
        self.data = Path(os.environ.get("XDG_DATA_HOME") or self.home / ".local/share")
        self.config = Path(os.environ.get("XDG_CONFIG_HOME") or self.home / ".config")
        if home:
            self.data, self.config = self.home / ".local/share", self.home / ".config"
        self.have = have

    def scan(self):
        games = []
        for read in (
            self.steam,
            self.heroic,
            self.lutris,
            self.bottles,
            self.faugus,
            self.epic,
        ):
            try:
                games += read()
            except ModuleNotFoundError as err:
                print(f"games: {read.__name__} needs {err.name}: pip install -r requirements.txt")
            except Exception as err:
                print(f"games: {read.__name__}: {err!r}")
        return games

    def _flatpak(self, app):
        return self.home / ".var/app" / app

    # --- Steam ---------------------------------------------------------------------------------

    def _steams(self):
        """`(Steam's folder, how to start it)`, each installed Steam once."""
        seen = set()
        flatpak = "com.valvesoftware.Steam"
        for root, command in (
            (self.data / "Steam", ["steam"]),
            (self.home / ".steam/steam", ["steam"]),
            (self.home / ".steam/debian-installation", ["steam"]),
            (self.home / "snap/steam/common/.local/share/Steam", ["steam"]),
            (self._flatpak(flatpak) / "data/Steam", ["flatpak", "run", flatpak]),
            (self._flatpak(flatpak) / ".local/share/Steam", ["flatpak", "run", flatpak]),
        ):
            if (root / "steamapps").is_dir() and root.resolve() not in seen:
                seen.add(root.resolve())
                yield root, command

    def steam(self):
        import vdf

        games = {}
        for root, command in self._steams():
            user = self._steam_user(root)
            played = self._steam_played(vdf, user)
            libraries = {root.resolve(): root}
            try:
                folders = vdf.loads(
                    (root / "steamapps/libraryfolders.vdf").read_text("utf-8", "replace")
                )
                for number, folder in folders.get("libraryfolders", {}).items():
                    path = folder.get("path") if isinstance(folder, dict) else folder
                    if number.isdigit() and path:
                        libraries.setdefault(Path(path).resolve(), Path(path))
            except (OSError, SyntaxError) as err:
                print(f"games: Steam's libraries: {err}")
            for library in libraries.values():
                for manifest in sorted((library / "steamapps").glob("appmanifest_*.acf")):
                    game = self._steam_game(vdf, root, user, command, manifest, played)
                    if game:
                        games.setdefault(game.key, game)
            for game in self._steam_shortcuts(vdf, user, command):
                games.setdefault(game.key, game)
        return list(games.values())

    @staticmethod
    def _steam_user(root):
        """The folder of the user who was signed in last."""

        def used(user):
            try:
                return (user / "config/localconfig.vdf").stat().st_mtime
            except OSError:
                return 0

        users = [user for user in (root / "userdata").glob("[0-9]*") if user.name != "0"]
        return max(users, key=used, default=None)

    @staticmethod
    def _steam_played(vdf, user):
        """`{app id: (last played, minutes)}`"""
        if user is None:
            return {}
        try:
            node = vdf.loads(
                (user / "config/localconfig.vdf").read_text("utf-8", "replace")
            )
        except (OSError, SyntaxError):
            return {}
        # older versions wrote some of these in lower case
        for name in ("userlocalconfigstore", "software", "valve", "steam", "apps"):
            node = next(
                (v for k, v in node.items() if k.lower() == name and hasattr(v, "items")), None
            )
            if node is None:
                return {}
        played = {}
        for app, values in node.items():
            if hasattr(values, "items"):
                last = _number(values.get("LastPlayed"))
                # a day after 1970 is Steam's date for "before we kept dates"
                played[app] = (last if last > 86400 else 0, _number(values.get("Playtime")))
        return played

    def _steam_game(self, vdf, root, user, command, manifest, played):
        try:
            state = vdf.loads(manifest.read_text("utf-8", "replace"))["AppState"]
        except (OSError, SyntaxError, KeyError):
            return None  # Steam is writing it, or a download was cut short
        app, name = str(state.get("appid", "")), _text(state.get("name"))
        if not app.isdigit() or not name or STEAM_TOOLS.match(name):
            return None
        if not _number(state.get("StateFlags")) & 4:  # fully installed
            return None
        last, minutes = played.get(app, (0, 0))
        return Game(
            key=f"steam:{app}",
            name=name,
            store="Steam",
            command=[*command, f"steam://rungameid/{app}"],
            cover=self._steam_cover(root, user, app),
            cover_url=f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app}/library_600x900.jpg",
            last_played=last,
            minutes=minutes,
            steam_id=app,
        )

    @staticmethod
    def _steam_grid(user, app):
        """The cover the user picked in Steam."""
        if user is not None:
            for ending in ("png", "jpg", "jpeg", "webp"):
                if found := _file(user, "config/grid", f"{app}p.{ending}"):
                    return found
        return None

    def _steam_cover(self, root, user, app):
        if found := self._steam_grid(user, app):
            return found
        cache = root / "appcache/librarycache"
        if found := _file(cache, f"{app}_library_600x900.jpg"):
            return found
        for name in ("library_600x900.jpg", "library_capsule.jpg", "header.jpg"):
            # newer versions put each picture in a folder named after its hash
            for found in sorted((cache / app).glob(f"**/{name}")):
                return found
        return None

    def _steam_shortcuts(self, vdf, user, command):
        """The games the user added to Steam by hand."""
        path = user and _file(user, "config/shortcuts.vdf")
        if not path:
            return []
        try:
            entries = vdf.binary_loads(path.read_bytes()).get("shortcuts", {})
        except (OSError, SyntaxError, ValueError) as err:
            print(f"games: Steam's shortcuts: {err}")
            return []
        games = []
        for entry in entries.values():
            entry = {key.lower(): value for key, value in entry.items()}
            name, app = _text(entry.get("appname")), entry.get("appid")
            if not name or not isinstance(app, int) or entry.get("ishidden"):
                continue
            app &= 0xFFFFFFFF
            if LAUNCHERS.match(name) or LAUNCHER_LINKS.search(
                f"{entry.get('exe', '')} {entry.get('launchoptions', '')}"
            ):
                continue
            icon = _text(entry.get("icon"))
            games.append(
                Game(
                    key=f"steam-shortcut:{app}",
                    name=name,
                    store="Steam",
                    command=[*command, f"steam://rungameid/{app << 32 | 0x02000000}"],
                    cover=self._steam_grid(user, app) or (icon and _file(icon)) or None,
                    last_played=_number(entry.get("lastplaytime")),
                    steam_id=str(app),
                )
            )
        return games

    # --- Heroic: Epic, GOG, Amazon and games added by hand -------------------------------------

    def heroic(self):
        flatpak = "com.heroicgameslauncher.hgl"
        native = ["heroic"] if self.have("heroic") else ["xdg-open"]  # an AppImage
        games = {}
        for root, command in (
            (self.config / "heroic", native),
            (self._flatpak(flatpak) / "config/heroic", ["flatpak", "run", flatpak]),
        ):
            if not root.is_dir():
                continue
            try:
                played = _json(root / "store/timestamp.json")
            except (OSError, ValueError):
                played = {}
            installed = {}  # by store
            files = sorted((root / "store_cache").glob("*_library.json"))
            for path in [*files, root / "sideload_apps/library.json"]:
                try:
                    library = _json(path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as err:
                    print(f"games: Heroic's {path.name}: {err}")
                    continue
                entries = library.get("library") or library.get("games") or []
                for entry in entries:
                    runner = _text(entry.get("runner")) or "sideload"
                    if runner not in installed:
                        installed[runner] = self._heroic_installed(root, runner)
                    game = self._heroic_game(root, command, entry, installed[runner], played)
                    if game:
                        games.setdefault(game.key, game)
        return list(games.values())

    @staticmethod
    def _heroic_installed(root, runner):
        """`{app: is it an add-on}`. GOG's library does not say what is installed, this does."""
        try:
            installed = _json(root / f"{runner}_store/installed.json").get("installed", [])
            return {e["appName"]: bool(e.get("is_dlc")) for e in installed if e.get("appName")}
        except (OSError, ValueError, AttributeError):
            return {}

    def _heroic_game(self, root, command, entry, installed, played):
        app, name = _text(entry.get("app_name")), _text(entry.get("title"))
        runner = _text(entry.get("runner")) or "sideload"
        if not app or not name or not re.fullmatch(r"\w+", runner):
            return None
        if not entry.get("is_installed") and app not in installed:
            return None
        if (entry.get("install") or {}).get("is_dlc") or installed.get(app):
            return None  # it starts with its game
        stores = {"legendary": "Epic", "gog": "GOG", "nile": "Amazon"}
        link = f"heroic://launch?appName={quote(app, safe='')}&runner={runner}"
        times = played.get(app) if isinstance(played, dict) else None
        times = times if isinstance(times, dict) else {}
        try:
            last = datetime.fromisoformat(times.get("lastPlayed", "").replace("Z", "+00:00"))
            last = int(last.timestamp())
        except (ValueError, AttributeError):
            last = 0
        return Game(
            key=f"heroic:{runner}:{app}",
            name=name,
            store=stores.get(runner, "Heroic"),
            command=[*command, link]
            if command == ["xdg-open"]
            else [*command, "--no-gui", link],
            cover=self._heroic_cover(root, entry),
            cover_url=_https(entry.get("art_square")) or _https(entry.get("art_cover")),
            last_played=last,
            minutes=_number(times.get("totalPlayed")),
        )

    @staticmethod
    def _heroic_cover(root, entry):
        """Heroic names a picture after the hash of the URL it asked for, often a resized one."""
        for url in (_text(entry.get("art_square")), _text(entry.get("art_cover"))):
            if url.startswith("/"):
                if found := _file(url):
                    return found
            for size in ("?h=800&resize=1&w=600", "?h=400&resize=1&w=300", "") if url else ():
                name = hashlib.sha256((url + size).encode()).hexdigest()
                if found := _file(root, "images-cache", name):
                    return found
        return None

    # --- Lutris --------------------------------------------------------------------------------

    def lutris(self):
        flatpak = "net.lutris.Lutris"
        games = []
        for data, cache, command in (
            (self.data, self.home / ".cache", ["lutris"]),
            (
                self._flatpak(flatpak) / "data",
                self._flatpak(flatpak) / "cache",
                ["flatpak", "run", flatpak],
            ),
        ):
            path = _file(data, "lutris/pga.db")
            if not path:
                continue
            db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=5)
            try:
                db.row_factory = sqlite3.Row
                rows = [dict(row) for row in db.execute("SELECT * FROM games WHERE installed = 1")]
            finally:
                db.close()
            for row in rows:
                name, slug = _text(row.get("name")), _text(row.get("slug"))
                # what Lutris starts through Steam is in Steam's own list
                if not name or row.get("hidden") or row.get("runner") == "steam":
                    continue
                cover = None
                for folder in (data / "lutris/coverart", cache / "lutris/coverart"):
                    for ending in ("jpg", "png"):
                        if slug and "/" not in slug:
                            cover = cover or _file(folder, f"{slug}.{ending}")
                games.append(
                    Game(
                        key=f"lutris:{row['id']}",
                        name=name,
                        store="Lutris",
                        command=[*command, f"lutris:rungameid/{row['id']}"],
                        cover=cover,
                        last_played=_number(row.get("lastplayed")),
                        minutes=_number((row.get("playtime") or 0) * 60),
                    )
                )
        return games

    # --- Bottles: what is in its Library -------------------------------------------------------

    def bottles(self):
        flatpak = "com.usebottles.bottles"
        games = {}
        for root, command in (
            (self.data / "bottles", ["bottles-cli"]),
            (
                self._flatpak(flatpak) / "data/bottles",
                ["flatpak", "run", "--command=bottles-cli", flatpak],
            ),
        ):
            path = _file(root, "library.yml")
            if not path:
                continue
            import yaml

            entries = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for entry in entries.values():
                if not isinstance(entry, dict) or entry.get("steam"):
                    continue
                game = self._bottles_game(root, command, entry)
                if game:
                    games.setdefault(game.key, game)
        return list(games.values())

    @staticmethod
    def _bottles_game(root, command, entry):
        name, program = _text(entry.get("name")), str(entry.get("id") or "")
        bottle = entry.get("bottle") if isinstance(entry.get("bottle"), dict) else {}
        bottle_name = _text(bottle.get("name"))
        # a bottle has a folder of its own, or an absolute path the user picked
        folder = root / "bottles" / (_text(bottle.get("path")) or bottle_name)
        if not name or not program or not bottle_name or not folder.is_dir():
            return None
        grid = _text(entry.get("thumbnail")).removeprefix("grid:")
        icon = _text(entry.get("icon"))
        return Game(
            key=f"bottles:{bottle_name}:{program}",
            name=name,
            store="Bottles",
            command=[*command, "run", "-b", bottle_name, "--program-id", program],
            cover=(grid and "/" not in grid and _file(folder, "grids", grid))
            or (icon and _file(root, icon))
            or None,
        )

    # --- Faugus --------------------------------------------------------------------------------

    def faugus(self):
        flatpak = "io.github.Faugus.faugus-launcher"
        games = {}
        for data, command in (
            (self.data, ["faugus-launcher"]),
            (self.config, ["faugus-launcher"]),  # where older versions kept it
            (self._flatpak(flatpak) / "data", ["flatpak", "run", flatpak]),
            (self._flatpak(flatpak) / "config", ["flatpak", "run", flatpak]),
        ):
            root = data / "faugus-launcher"
            path = _file(root, "games.json")
            for entry in _json(path) if path else ():
                if not isinstance(entry, dict):
                    continue
                app, name = _text(entry.get("gameid")), _text(entry.get("title"))
                if not app or not name or entry.get("hidden") or entry.get("runner") == "Steam":
                    continue
                folder = Path(_text(entry.get("path"))).expanduser().parent
                games.setdefault(
                    f"faugus:{app}",
                    Game(
                        key=f"faugus:{app}",
                        name=name,
                        store="Faugus",
                        command=[*command, "--game", app],
                        cover=self._faugus_cover(root, app, entry),
                        # games that look for their files beside them leave at once anywhere else
                        folder=str(folder) if folder.is_absolute() and folder.is_dir() else None,
                    ),
                )
        return list(games.values())

    @staticmethod
    def _faugus_cover(root, app, entry):
        for key in ("cover", "banner"):
            path = _text(entry.get(key))
            if path and (found := _file(Path(path).expanduser())):
                return found
        if "/" not in app:
            for folder in ("covers", "banners", "icons"):
                if found := _file(root, folder, f"{app}.png"):
                    return found
        return None

    # --- the Epic launcher for Linux -----------------------------------------------------------

    def epic(self):
        root = self.data / "com.epicgames.eglv2"
        path = _file(root, "installations.jsonl")
        if not path:
            return []
        installed = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
                number = entry.get("installationId")
            except (ValueError, AttributeError):
                continue  # a line that was cut short
            if number:  # the last line about a game counts
                installed[number] = entry
        catalog = {}
        for file in sorted((root / "cache").glob("*/catalog-cache.json")):
            for number, entry in (_json(file).get("items") or {}).items():
                catalog[number] = entry.get("item") or {}
        games = {}
        for entry in installed.values():
            item = catalog.get(entry.get("itemId"), {})
            if (
                entry.get("deleted")
                or not entry.get("complete")
                or entry.get("parentInstallationId")
                or entry.get("isFab")
                or item.get("mainGameItem")
            ):
                continue
            releases = item.get("releaseInfo") or []
            app = next(
                (
                    release["appId"]
                    for release in releases
                    if release.get("appId") and entry.get("platform") in release.get("platform", [])
                ),
                entry.get("artifactId"),
            )
            name = _text(item.get("title")) or Path(_text(entry.get("dir"))).name
            if not app or not name or not entry.get("namespace"):
                continue
            number = "%3A".join(
                quote(part, safe="") for part in (entry["namespace"], entry["itemId"], app)
            )
            link = f"com.epicgames.launcher://apps/{number}?action=launch&silent=true"
            program = "epic-games-launcher"
            games[number] = Game(
                key=f"epic:{number}",
                name=name,
                store="Epic",
                command=[program if self.have(program) else "xdg-open", link],
            )
        return list(games.values())


def desktop_games(apps, taken):
    """The applications that are games, of `apps` (Gio.DesktopAppInfo), without those named in `taken`."""
    games = []
    for app in apps:
        try:
            if not app.should_show():
                continue
            kinds = (app.get_categories() or "").split(";")
            number, name = app.get_id() or "", _text(app.get_name())
            line = app.get_commandline() or ""
        except (AttributeError, TypeError):
            continue
        # a tool for games is a Utility as well
        if "Game" not in kinds or {"Utility", "Settings", "PackageManager"} & set(kinds):
            continue
        if not name or LAUNCHERS.search(number) or LAUNCHER_LINKS.search(line):
            continue
        if TOOLS.search(number.removesuffix(".desktop")) or TOOLS.search(name):
            continue
        if same_name(name) in taken:
            continue
        games.append(
            Game(
                key=f"desktop:{number}",
                name=name,
                store="PC",
                command=["gtk-launch", number.removesuffix(".desktop")],
                cover=_icon_file(app),
                icon=_icon_name(app),
            )
        )
    return games


def _icon_file(app):
    icon = app.get_icon()
    path = icon.get_file().get_path() if hasattr(icon, "get_file") else None
    return _file(path) if path else None


def _icon_name(app):
    icon = app.get_icon()
    names = icon.get_names() if hasattr(icon, "get_names") else None
    return names[0] if names else None


def same_name(name):
    return re.sub(r"[\W_]+", "", name).casefold()


class GameLibrary:
    """The games, read again each time they are asked for, and their covers by id."""

    def __init__(self, scanner=None, apps=lambda: ()):
        self._scanner = scanner or Scanner()
        self._apps = apps
        self._lock = threading.Lock()
        self._games = {}

    def games(self):
        """Every game, by name (blocking: run in a thread)."""
        found = self._scanner.scan()
        try:
            found += desktop_games(self._apps(), {same_name(game.name) for game in found})
        except Exception as err:
            print(f"games: applications: {err!r}")
        found.sort(key=lambda game: (game.name.casefold(), game.store))
        with self._lock:
            self._games = {game.id: game for game in found}
        return found

    def get(self, number):
        with self._lock:
            game = self._games.get(number)
        if game is None:  # jfremote was restarted since the phone got its list
            game = next((g for g in self.games() if g.id == number), None)
        return game

    def cover(self, number):
        """`(bytes, media type)` of a game's cover, None when it has none that is a picture."""
        game = self.get(number)
        if game is None or game.cover is None:
            return None
        try:
            if game.cover.stat().st_size > COVER_MAX_BYTES:
                return None
            data = game.cover.read_bytes()
        except OSError:
            return None
        for start, kind in IMAGES.items():
            if data.startswith(start):
                return data, kind
        return None


if __name__ == "__main__":  # what it finds here
    from gi.repository import Gio

    for found in GameLibrary(apps=Gio.AppInfo.get_all).games():
        print(f"{found.store:8} {found.name}{'' if found.cover or found.icon else '  (no picture)'}")
