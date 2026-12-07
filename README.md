# jfremote

The server for the **jfremote Android app**: a remote control for the jff compositor. The phone
becomes a touchpad, keyboard, volume control and launcher for the PC. There is no web page, the
app talks to the server through a websocket (`/ws`) and a few JSON routes.

## What it does

- Pointer: move, click, scroll and window drag, through jff's IPC (`jff_ipc.py`).
- Keys: typed through a virtual keyboard (`virtual_input.py`, uinput).
- Volume (`pactl` or `amixer`), fullscreen, overview, close window.
- Lists for the app: the menu cards (`menu.json`), installed apps, Steam games, monitors, scripts.
- Windows for the app: `GET /api/windows`, `POST /api/windows/<id>/focus`, and `/ws/windows`, which streams the window list and live thumbnails (jff's `window-thumbnail`, sent as JPEG) only while a client keeps it open.
- Opens streaming sites in the browser, runs the scripts in `scripts/`, receives files from the phone (the share sheet, the Commands screen) into `~/Downloads`, or the folder set in the app or by `upload_dir`.

## Setup

Needs Python 3.11+, a running jff, `python-evdev` with write access to `/dev/uinput`, GTK 4 (PyGObject)
and `pactl` or `amixer`.

1. `pip install -r requirements.txt`
2. Put a token in `~/.config/jfremote.ini` (or `config/jfremote.ini`):

   ```
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   ```toml
   local_network_range = "192.168.1.0/24"   # empty: the network of this PC
   api_token = "the token"
   ```

3. `python jfremote.py`, then allow the port, for example `sudo ufw allow from 192.168.1.0/24 to any port 5000`.
4. In the app's Settings: the PC address, port 5000 and the same token.

Every request needs `Authorization: Bearer <token>` (only `/static/` is open), and the websocket
refuses phones outside `local_network_range`.

## Configuration

`~/.config/jfremote.ini` is read first, then `config/jfremote.ini`:

| key                              | meaning                                               |
| -------------------------------- | ----------------------------------------------------- |
| `api_token`                      | the token the app sends                               |
| `local_network_range`            | networks allowed on the websocket                     |
| `temporary_cursor_size`          | cursor size while you move the pointer from the phone |
| `touchpad_speed`, `scroll_speed` | sent to the app                                       |
| `upload_dir`                     | folder for files sent from the phone (default `~/Downloads`; the app's Settings can choose another) |
| `upload_roots`                   | the only places a phone may write files in, the folder it chooses included (default `["~"]`) |

## Menu cards

`menu.json` is the list the app shows in its menu: `name`, `icon` (a URL or `/static/...`), `url` and an
optional `position`. A `url` starting with `http` is opened in the browser on the PC, `/steam`,
`/commands` open the app's own screens.

## Scripts

Every `.py` file in `scripts/` is a button in the app's Commands screen. The line `LABEL: Name` in the
file gives the button its text.

## Notes on jff

- Pointer moves use jff's `pointer-stream`: one connection that stays open, and the phone's
  `move_cursor_rel` (dx, dy) becomes `move-cursor-rel DX DY` lines jff does not answer. Moves that
  arrive together are added up, so nothing is lost and there is no queue. The phone's position
  questions (`get_cursor_position`) are answered by jff's `cursor-position`, asked on the same
  connection after the moves. The older absolute `move_cursor` command still works.
- With a jff that has no `pointer-stream` (older than `move-cursor-rel`) jfremote falls back to one
  request per move and keeps track of the pointer itself: the first move after starting puts the
  pointer in the middle of the first monitor, and every click resyncs it.
- The overview button runs jff's `toggle-overview`.
