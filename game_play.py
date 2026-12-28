"""Plays a game of the library on a monitor of its own, as big as the phone's screen.

The game is started with a mark in its environment, and jff opens every window of the programs that
have it on that monitor (`open-on`): the launcher first, then the game. The phone sees the window in
front. A phone that leaves finds the game again: until then it is minimized on the PC, and frozen.

With a jff that has seats the game also gets a mouse and keyboard of its own (`player_seat`). A Steam
that runs already starts an X11 game on those of the PC, unless its launch options are
`jff msg run-on-seat auto %command%`.
"""

import asyncio
import json
import os
import re
import select
import shlex
import signal
import threading
import time
from pathlib import Path

from jff_ipc import JffError, create_output
from jfremote_audio import X11Error, is_x11_bridge, x11_pids_of_window
from player_seat import SeatInput, free_seat, x_display

MARK = "JFREMOTE_GAME"
SIDE_MIN, SIDE_MAX = 320, 3840
LOOK_S = 0.25  # between two looks at the windows
CURSOR_S = 0.08  # and at the cursor
QUIET_S = 6.0  # no window and no process for this long: the game is over
OPEN_S = 60.0  # the same before its first window: Steam syncs the saves first
START_S = 240.0  # processes, but no window
ADOPT_S = 12.0  # an app that runs already opens the new window itself, without the mark
MAIN_S = 15.0  # after its last new window a game knows how big it is
CLOSE_S = 5.0  # a game may save before it goes, or ask something
KILL_S = 2.0  # between asking a process to end and ending it
FREEZE_TRIES = 5  # an X11 window can be frozen once the X server knows it has the keyboard

# what the Protons that can do HDR look at, it only works without X11
HDR_ENV = ("PROTON_ENABLE_WAYLAND=1", "PROTON_ENABLE_HDR=1", "DXVK_HDR=1")

# freezing one of these would stop more than the game
SHARED = re.compile(r"^(steam(webhelper)?$|heroic|net\.lutris|lutris|com\.usebottles)", re.I)


class Play:
    """One game on one phone's monitor."""

    def __init__(self, phone, game, size, scale=1, hdr=0, fps=60, sound=2):
        self.phone, self.game, self.size, self.scale = phone, game, size, scale
        self.hdr_wanted = hdr  # the peak of the phone's screen in cd/m², 0 for SDR
        self.fps = fps
        self.sound = sound  # channels
        self.sink = None  # the name and index of the surround output the game plays on
        self.hdr = False  # jff made an HDR monitor
        self.desk = not game.command  # a monitor for any app, no game
        self.output = None
        self.area = None  # x, y, width, height on the desktop
        self.opened = []  # (application, the windows there were, when)
        self.users = 1
        self.windows = set()  # every window that was on the monitor
        self.arranged = set()
        self.pointer = None
        self.alive = self.shown = time.monotonic()  # last seen: a process, a window
        self.looked = 0.0
        self.own = False  # the game's own process was there, not only its launcher's
        self.freeze = not self.desk
        self.main = []  # holds the monitor as the main one for X11 games while they start
        self.new_window = None  # when the last one came
        self.closing = False  # the phone asked for it
        self.seat = None  # the one its programs are started on
        self.on_seat = False  # the window in front is on it

    @property
    def marks(self):
        return marks_of(self.game)


def marks_of(game):
    """What the processes of a game have in their environment, the surest last."""
    marks = [f"{MARK}={game.id}"]
    link = next((part for part in game.command if "steam://rungameid/" in part), None)
    if link:  # a Steam that runs already starts the game itself, with this
        marks.append(f"SteamGameId={link.rsplit('/', 1)[1]}")
    return marks


def same_app(application, app_id):
    """Whether a window with this app id is likely of that desktop file."""
    application, app_id = application.casefold(), (app_id or "").casefold()
    last = app_id.rsplit(".", 1)[-1]
    return bool(app_id) and (
        application in (app_id, last) or application.rsplit(".", 1)[-1] in (app_id, last)
    )


def processes(marks, proc=Path("/proc")):
    """The processes that have one of `marks` in their environment."""
    wanted = {mark.encode() for mark in marks}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if not wanted.isdisjoint((entry / "environ").read_bytes().split(b"\0")):
                yield int(entry.name)
        except OSError:
            continue  # somebody else's, or gone


def running(marks, proc=Path("/proc")):
    return next(processes(marks, proc), None) is not None


def owners(view):
    """The processes of a window, none when it is not certain whose it is."""
    pid = view.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return []
    if not is_x11_bridge(pid):
        return [pid]
    found = x11_pids_of_window(pid, view.get("app_id") or "", view.get("title") or "")
    return found if len(found) == 1 else []


def end(pids, wait=KILL_S):
    """Ends processes, the hard way when asking does not do it. A launcher stays."""
    fds = []
    for pid in pids:
        try:
            fd = os.pidfd_open(pid)  # the number may be another's by the time it is used
        except OSError:
            continue
        try:
            name = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            name = ""
        if pid <= 1 or pid == os.getpid() or not name or SHARED.match(name):
            os.close(fd)
            continue
        fds.append(fd)
    for sign in (signal.SIGTERM, signal.SIGKILL):
        for fd in fds:
            try:
                signal.pidfd_send_signal(fd, sign)
            except OSError:
                pass  # gone already
        until = time.monotonic() + wait
        while sign == signal.SIGTERM and fds and time.monotonic() < until:
            if len(select.select(fds, [], [], 0)[0]) == len(fds):
                break
            time.sleep(0.05)
    for fd in fds:
        os.close(fd)
    return len(fds)


def ask_to_close(jff, view):
    """A frozen app hears nothing, so it runs again first. It stays minimized."""
    # looked up again: another window of the same app may have thawed it just now
    view = next((v for v in jff.windows() if v["id"] == view["id"]), None)
    if view is None:
        return
    if view.get("frozen"):
        jff.toggle_freeze(view["id"])
    jff.close(view["id"])


def close_window(jff, find, force=False, wait=CLOSE_S):
    """Closes the window `find()` gives until it gives None. Returns whether it is gone. Blocking."""
    view = find()
    if view is None:
        return True
    if force:
        end(owners(view))
    else:
        ask_to_close(jff, view)
    until = time.monotonic() + wait
    while time.monotonic() < until:
        if find() is None:
            return True
        time.sleep(0.1)
    return False


class GamePlays:
    """One game per phone. Every method blocks: run it in a thread."""

    def __init__(self, jff, state_file, delay=4.0, alive=running, speakers=None, main=None):
        self._jff = jff
        self._main = main  # `x11_primary.primaries`
        self._speakers = speakers
        self._file = state_file
        self._delay = delay
        self._alive = alive
        self._lock = threading.RLock()
        self._plays = {}  # phone -> Play
        self._timers = {}
        self._left = {}  # game id -> its windows, after the phone left
        self._hands = {}  # seat -> its input

    def start(self):
        """Take away the monitors and sound outputs an earlier run left."""
        if self._speakers:
            self._speakers.start()
        try:
            left = json.loads(self._file.read_text())
        except (OSError, ValueError):
            return
        for output in left if isinstance(left, list) else []:
            self._try(f"output remove {output}")
        self._file.unlink(missing_ok=True)

    def owns(self, phone, view_id):
        play = self._plays.get(phone)
        return play is not None and view_id in play.windows

    def sink(self, phone, view_id):
        """The index of the output a window's sound belongs on, None for the PC's own."""
        play = self._plays.get(phone)
        return play.sink[1] if play and play.sink and view_id in play.windows else None

    def hand(self, phone):
        """The mouse and keyboard of the game a phone plays, None when those are the PC's."""
        play = self._plays.get(phone)
        if play is None or not play.users or not play.on_seat:
            return None
        return self._hands.setdefault(play.seat, SeatInput(self._jff, play.seat))

    def running_games(self, games):
        """The ids of the `games` that have a window."""
        views = self._jff.windows()
        with self._lock:
            return {game.id for game in games if self._known(game, views)}

    def enter(self, phone, game, width, height, scale=1, hdr=0, fps=60, sound=2):
        """The phone wants to play: starts the game, or brings back the one it left."""
        size = tuple(max(SIDE_MIN, min(SIDE_MAX, int(n))) // 2 * 2 for n in (width, height))
        with self._lock:
            self._cancel(phone)
            play = self._plays.get(phone)
            if play is not None:
                here = any(o.get("name") == play.output for o in self._jff.outputs())
                was = (play.game.id, play.size, play.scale, play.hdr_wanted, play.fps, play.sound)
                same = was == (game.id, size, scale, hdr, fps, sound)
                if same and here:
                    play.users += 1
                    return play
                self._leave(play)
            if game.command and any(
                other.game.id == game.id for other in self._plays.values()
            ):
                raise JffError("this game is on another phone")
            play = Play(phone, game, size, scale, hdr, fps, sound)
            play.pointer = self._pointer()
            self._make_monitor(play)
            self._plays[phone] = play
            self._save()
            if sound > 2 and self._speakers:
                play.sink = self._speakers.make(sound)
            try:
                if scale != 1:
                    self._try(f"output-scale {play.output} {scale:g}")
                self.measure(play)
                there = self._jff.windows()
                views = self._known(game, there)
                play.seat = self._seat(play, there, views)
                for mark in play.marks:
                    self._mark(play, mark)
                for view in reversed(views):  # the one in front last
                    self._bring(play, view)
                if not views and game.command:
                    display = self._x_display(play)
                    # it opens as big as the main monitor, and may stay that big
                    play.main = self._main(play.output, display) if self._main else []
                    self._launch(play, display)
            except JffError as err:
                self._leave(play)
                if "not a window id" in str(err):  # how an older jff refuses `open-on`
                    raise JffError("this needs a newer jff (open-on)") from err
                raise
            return play

    def _seat(self, play, there, views):
        """The seat for a game: the one it is on, or one nobody has. None with an older jff."""
        if play.desk or not all("seat" in view for view in there):
            return None
        mine = next((view["seat"] for view in views if view["seat"]), None)
        taken = {view["seat"] for view in there} | {p.seat for p in self._plays.values()}
        return mine or free_seat(taken)

    def _mark(self, play, mark):
        if play.seat:
            try:
                self._jff.request(f"open-on {play.output} {mark} seat={play.seat}")
                return
            except JffError as err:
                print(f"play: no seat: {err}")
                play.seat = None  # a jff without them
        self._jff.request(f"open-on {play.output} {mark}")

    def _x_display(self, play):
        """The X server of its seat, for a game that is started here and not by a Steam that runs."""
        if not play.seat or len(play.marks) > 1:
            return None
        try:
            return x_display(self._jff, play.seat)
        except JffError as err:
            print(f"play: no X server for {play.seat}: {err}")
            return None

    def _make_monitor(self, play):
        made = create_output(self._jff, *play.size, play.fps, play.hdr_wanted)
        play.output, play.hdr = made["output"], made.get("hdr") is True

    def measure(self, play):
        """Where the monitor is now, others can come and go."""
        for output in self._jff.outputs():
            if output.get("name") == play.output:
                play.area = tuple(output[key] for key in ("x", "y", "width", "height"))

    def area(self, phone):
        play = self._plays.get(phone)
        return play and play.area

    def open(self, play, application):
        """Start a desktop file (its id, without `.desktop`) on the monitor of `play`."""
        there = {view["id"] for view in self._jff.windows()}
        play.opened.append((application, there, time.monotonic()))
        self._jff.request(
            f"spawn-sh env {play.marks[0]} gtk-launch {shlex.quote(application)}"
        )

    def _adopt(self, play, views):
        now = time.monotonic()
        play.opened = [one for one in play.opened if now - one[2] < ADOPT_S]
        for one in list(play.opened):
            for view in views:
                if view["id"] in one[1] or not same_app(one[0], view.get("app_id")):
                    continue
                play.opened.remove(one)
                if view.get("output") != play.output:
                    self._bring(play, view)
                break

    def put_away(self, number):
        self._try(f"minimize {number}")

    def release(self, play):
        """The phone stopped watching. The game waits a little, the wifi may only have blinked."""
        with self._lock:
            if self._plays.get(play.phone) is not play:
                return
            play.users = max(0, play.users - 1)
            if play.users:
                return
            self._cancel(play.phone)
            timer = threading.Timer(self._delay, self._settle, (play,))
            timer.daemon = True
            self._timers[play.phone] = timer
            timer.start()

    def leave(self, play):
        """The person is done."""
        with self._lock:
            if self._plays.get(play.phone) is play:
                self._cancel(play.phone)
                self._leave(play)

    def close(self, phone, game, force=False, wait=CLOSE_S):
        """Closes a game, whether the phone plays it or left it. Returns whether it is gone, a game
        may ask something first or not listen: `force` ends its processes then."""
        with self._lock:
            if any(p.game.id == game.id and p.phone != phone for p in self._plays.values()):
                raise JffError("this game is on another phone")
            play = self._plays.get(phone)
            play = play if play is not None and play.game.id == game.id else None
            marks = marks_of(game)[-1:]
            views = self._windows_of(game, play)
            if play:
                play.closing = True
            if force:
                pids = set(processes(marks))
                end(pids or {pid for view in views for pid in owners(view)})
            else:
                for view in views:
                    ask_to_close(self._jff, view)
        until = time.monotonic() + wait
        while time.monotonic() < until:
            if not self._windows_of(game, play) and (views or not self._alive(marks)):
                return True
            time.sleep(0.1)
        if play:
            play.closing = False
        return False

    def _windows_of(self, game, play):
        """Its windows, a launcher that opened it is none of them."""
        views = self._jff.windows()
        ids = {view["id"] for view in self._known(game, views)} | (play.windows if play else set())
        return [
            view
            for view in views
            if view["id"] in ids and not SHARED.match(view.get("app_id") or "")
        ]

    def shutdown(self):
        with self._lock:
            for play in list(self._plays.values()):
                self._cancel(play.phone)
                self._leave(play)

    def front(self, play):
        """The window to show, None when the game has none now."""
        if play.desk:
            self._adopt(play, self._jff.windows())
        else:
            self._look(play)
            self._hold_main(play)
        # a Steam that was started here has its own window, no use once the game runs
        after = play.own and len(play.marks) > 1
        views = [
            view
            for view in self._jff.windows()
            if view.get("output") == play.output
            and not (after and SHARED.match(view.get("app_id") or ""))
            and not view.get("minimized")
            and view.get("width", 0) >= 64
            and view.get("height", 0) >= 64
        ]
        for view in views:
            if view["id"] not in play.arranged:
                self._arrange(play, view)
        if views:
            play.alive = play.shown = time.monotonic()
        # jff lists the window used last first. One on the seat of the game has the player's focus
        seated = [view for view in views if play.seat and view.get("seat") == play.seat]
        first = seated or [view for view in views if view.get("focused")] or views
        play.on_seat = bool(seated)
        return first[0] if first else None

    def _hold_main(self, play):
        """The focus of the PC changes the main monitor, so it is set again until the game is up."""
        if play.main and time.monotonic() - (play.new_window or time.monotonic()) < MAIN_S:
            with self._lock:
                for main in play.main:
                    try:
                        main.hold()
                    except (OSError, X11Error):
                        play.main = []  # the X server is gone
                        break

    def over(self, play):
        """Why there will be no window any more, None while there may be one."""
        self._look(play)
        now = time.monotonic()
        if play.closing and now - play.shown > 1.0:
            return ""
        started = play.own or play.windows
        if now - play.alive > (QUIET_S if started else OPEN_S):
            return "" if started else f"{play.game.name} did not start"
        if now - play.shown > START_S:
            return f"{play.game.name} opened no window"
        return None

    def _look(self, play):
        now = time.monotonic()
        if now - play.looked < 1.0:
            return
        play.looked = now
        if self._alive(play.marks[-1:]):
            play.own = True
            play.alive = now
        elif not play.own and self._alive(play.marks):
            play.alive = now

    # --- the steps -----------------------------------------------------------------------------

    def _known(self, game, views):
        """The windows of a game that runs already, the one in front first."""
        ids = self._left.get(game.id, ())
        name = f"steam_app_{game.steam_id}" if game.steam_id else None
        found = [v for v in views if v["id"] in ids or (name and v.get("app_id") == name)]
        if not found:
            self._left.pop(game.id, None)
        return found

    def _launch(self, play, display=None):
        game = play.game
        env = [f"{MARK}={game.id}"]
        if play.seat and len(play.marks) == 1:
            env.append(f"JFF_SEAT={play.seat}")
            env += [f"DISPLAY={display}"] if display else []
        if play.hdr:
            env += [*HDR_ENV, f"WAYLANDDRV_PRIMARY_MONITOR={play.output}"]
        if play.sink:
            env.append(f"PULSE_SINK={play.sink[0]}")
        line = shlex.join(["env", *env, *game.command])
        if game.folder:
            line = f"cd {shlex.quote(game.folder)} && {line}"
        self._jff.request(f"spawn-sh {line}")

    def _bring(self, play, view):
        number = view["id"]
        # its player has the focus on their seat: whoever is at the PC gets theirs back
        before = self._jff.focused() if view.get("seat") else None
        if view.get("minimized"):
            self._jff.unminimize(number)
        self._jff.focus(number)  # also thaws it
        self._jff.request(f"move-to-monitor {play.output} {number}")
        if before and before["id"] != number:
            self._try(f"focus {before['id']}")

    def _arrange(self, play, view):
        """A window that is new on the monitor."""
        number = view["id"]
        play.windows.add(number)
        play.arranged.add(number)
        play.new_window = time.monotonic()
        width, height = play.size
        big = view["width"] * view["height"] >= width * height * 0.3
        big = (view.get("maximized") or big) and not play.desk
        if big and not view.get("fullscreen"):
            self._try(f"fullscreen {number}")
        # or it would go out of sight when somebody at the PC changes workspace
        if not view.get("sticky"):
            self._try(f"sticky {number}")

    def _leave(self, play):
        self._plays.pop(play.phone, None)
        pointer = self._pointer()
        try:
            views = [v for v in self._jff.windows() if v.get("output") == play.output]
        except JffError as err:
            print(f"play: {err}")
            views = []
        seated = [v for v in views if v.get("seat")]
        front = next(iter(seated or [v for v in views if v.get("focused")] or views), None)
        if front and play.freeze and not SHARED.match(front.get("app_id") or ""):
            self._freeze(front)
        for view in views:
            self._try(f"unsticky {view['id']}")
            if not view.get("minimized"):
                self._try(f"minimize {view['id']}")
        if views:
            self._left[play.game.id] = {view["id"] for view in views}
        for main in play.main:
            main.let_go()
        play.main = []
        inside = self._inside(pointer, play.output)
        self._try(f"output remove {play.output}")
        if play.sink:
            self._speakers.remove(play.sink[0])
        self._save()
        if inside and play.pointer is not None:
            self._try(f"move-cursor {round(play.pointer[0])} {round(play.pointer[1])}")

    def _freeze(self, view):
        for _ in range(FREEZE_TRIES):
            try:
                if not view.get("focused") and not view.get("seat"):
                    self._jff.focus(view["id"])
                self._jff.toggle_freeze(view["id"])
                return
            except JffError as err:
                problem = err
                time.sleep(0.1)
        print(f"play: not frozen: {problem}")

    def _settle(self, play):
        with self._lock:
            if self._plays.get(play.phone) is play and not play.users:
                self._timers.pop(play.phone, None)
                self._leave(play)

    def _cancel(self, phone):
        timer = self._timers.pop(phone, None)
        if timer is not None:
            timer.cancel()

    def _try(self, line):
        try:
            return self._jff.request(line)
        except JffError as err:
            print(f"play: {line}: {err}")
            return None

    def _pointer(self):
        try:
            return self._jff.cursor_position()
        except JffError:
            return None

    def _inside(self, at, output):
        try:
            area = next(o for o in self._jff.outputs() if o.get("name") == output)
            dx, dy = at[0] - area["x"], at[1] - area["y"]
            return 0 <= dx <= area["width"] and 0 <= dy <= area["height"]
        except (JffError, StopIteration, KeyError, TypeError):
            return False

    def _save(self):
        try:
            if not self._plays:
                self._file.unlink(missing_ok=True)
                return
            tmp = self._file.with_suffix(".tmp")
            tmp.write_text(json.dumps([play.output for play in self._plays.values()]))
            os.chmod(tmp, 0o600)
            tmp.replace(self._file)
        except OSError as err:
            print(f"play: could not write {self._file}: {err}")


async def tell_cursor(jff, send, pool=None, hand=lambda: None):
    """Sends `{"cursor": ...}`, jff's `cursor-image`, whenever the cursor changes, null while the game shows
    none. `hand()` is the input of the game, whose cursor it is then. Ends by itself with a jff that has
    no `cursor-image`."""
    known, whose = "", None
    while True:
        seat = hand()
        if seat is not whose:
            known, whose = "", seat
        line = f"seat {seat.name} cursor-image" if seat else "cursor-image"
        try:
            now = await asyncio.get_running_loop().run_in_executor(
                pool, jff.request, f"{line} {known}".strip()
            )
        except JffError as err:
            if "unknown command" in str(err):
                return
            now = {"same": True}  # it changed just now, or jff is busy
        if not now.get("same"):
            known = now["number"]
            keys = ("width", "height", "hot_x", "hot_y", "scale", "rgba")
            await send({"cursor": None if now["hidden"] else {key: now[key] for key in keys}})
        await asyncio.sleep(CURSOR_S)


class Show:
    """Sends a phone the window of its game that is in front, and the next one when that changes.

    `send` takes a dict or the bytes of a frame, `open_stream(view_id)` gives a `WindowStreamConn`,
    `follow(conn)` keeps its bitrate at what the link takes, `allowed()` says whether the phone may
    still watch. What blocks runs in `pool`.
    """

    def __init__(self, plays, play, send, open_stream, follow, allowed, pool):
        self._plays, self._play, self._send = plays, play, send
        self._open, self._follow, self._allowed, self._pool = open_stream, follow, allowed, pool
        self._conn = None
        self._wanted = None  # the window to show
        self._shown = None
        self._ended = None
        self._changed = asyncio.Event()

    def request_keyframe(self):
        if self._conn is not None:
            self._conn.request_keyframe()

    async def run(self):
        """Until the game is over (why, "" when it was closed) or the phone may not watch (None)."""
        watcher = asyncio.ensure_future(self._watch())
        await self._send({"waiting": self._play.game.name})
        try:
            while True:
                while self._wanted is None and self._ended is None:
                    self._changed.clear()
                    await self._changed.wait()
                if self._ended is not None:
                    return self._ended[0]
                await self._stream(self._wanted)
        finally:
            watcher.cancel()
            self._close()

    def _close(self):
        if self._conn is not None:
            self._conn.close()  # also wakes a blocked read

    async def _blocking(self, call, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, call, *args)

    async def _watch(self):
        candidate, checked, locked = None, 0.0, None
        while self._ended is None:
            view, over = None, None
            try:
                if time.monotonic() - checked > 1.0:
                    checked = time.monotonic()
                    if not await self._blocking(self._allowed):
                        self._end(None)
                        return
                view = await self._blocking(self._plays.front, self._play)
                if view is None:
                    over = await self._blocking(self._plays.over, self._play)
            except JffError as err:
                over = f"jff does not answer: {err}"
            if over is not None:
                self._end(over)
                return
            # None from an older jff: the phone goes by its own setting then
            if view and view.get("pointer_locked") != locked:
                locked = view.get("pointer_locked")
                await self._send({"pointer_locked": locked})
            number = view and view["id"]
            if self._shown is None:
                self._wanted = view
            elif number not in (None, self._shown) and number == candidate:
                self._wanted = view  # in front for two looks, not only passing
                self._close()
            candidate = number
            self._changed.set()
            await asyncio.sleep(LOOK_S)

    def _end(self, why):
        self._ended = (why,)
        self._close()
        self._changed.set()

    async def _stream(self, view):
        try:
            conn = await self._blocking(self._open, view["id"])
        except JffError as err:
            print(f"play: {err}")  # it closed just now, or has no picture yet
            await asyncio.sleep(LOOK_S)
            self._wanted = None
            return
        self._conn, self._shown = conn, view["id"]
        follower = asyncio.ensure_future(self._follow(conn))
        try:
            await self._send(
                {
                    "window": {
                        "id": view["id"],
                        "app_id": view.get("app_id"),
                        "title": view.get("title"),
                    }
                }
            )
            keys = ("width", "height", "fps", "encoder", "gpu")
            stream = {key: conn.info.get(key) for key in keys}
            await self._send({"stream": {**stream, "video": conn.video, "hdr": conn.hdr}})
            while True:
                try:
                    frame, flags = await self._blocking(conn.read_frame)
                except OSError:
                    break
                if flags & 2:
                    break
                await self._send(frame)
        finally:
            follower.cancel()
            self._conn, self._shown = None, None
            if self._wanted and self._wanted["id"] == view["id"]:
                self._wanted = None
            conn.close()
        if self._ended is None and self._wanted is None:
            await self._send({"waiting": self._play.game.name})
