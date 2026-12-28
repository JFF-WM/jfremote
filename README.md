# jfremote

The server for the **jfremote Android app**: a remote control for the jff compositor. The phone
becomes a touchpad, keyboard, volume control and launcher for the PC. There is no web page, the
app talks to the server through a websocket (`/ws`) and a few JSON routes.

## What it does

- Pointer: move, click, scroll, screen zoom (jff's `zoom` magnifier, the `zoom` command) and window drag, through jff's IPC (`jff_ipc.py`).
- Keys: typed through a virtual keyboard (`virtual_input.py`, uinput).
- Gamepad: a virtual one that vibrates. One for each player, up to four: `gamepad_button`, `gamepad_state` and `gamepad_reset` take the player last, from 0 (without, the first; a reset without one is for all). These are the phone's own players. Which one of the PC's each is, `pad_seats.py` says over all phones, and tells the phone: `{"pad_player": [its own, the PC's]}`. The other players' appear with their first press and go when they leave. What a game asks of its motors goes to the phone that last used that pad, as `{"rumble": [strong, weak, ms, player]}` on `/ws` (motors 0 to 255).
- A controller with a gyro or a touchpad: its player gets a virtual DualSense instead (`dualsense.py`, uhid), which Steam, SDL and Proton take for a real one, vibration included. `gamepad_plug` says which kind a player has, `gamepad_motion` and `gamepad_touch` what it does. It needs a permission, see below.
- Volume (`pactl` or `amixer`), fullscreen, overview, close window.
- Lists for the app: the menu cards (`menu.json`), installed apps, Steam games, monitors, scripts.
- Games: `GET /api/games` lists what is installed through Steam (also games added to it by hand), Heroic, Lutris, Bottles (its Library), Faugus and the Epic launcher, native or from Flathub, and applications that are games, with covers and when each was played (`game_library.py`). It needs the menu permission.
- Play: `/ws/play/<id>` starts one of those games on a virtual monitor as big as the phone's screen and streams the window in front, a launcher first and then the game. When the phone leaves, the game is frozen and minimized on the PC, and playing it again continues it (`game_play.py`). It needs the menu permission and a jff with `open-on`. `POST /api/games/<id>/close` closes a game, also one that was left (`/api/windows/<id>/close` does it for any window): `{"closed": false}` means it is still there, it may ask something first, and `{"force": true}` ends its processes. A launcher stays open. With a jff that has `run-on-seat` the game gets a mouse and keyboard of its own (`player_seat.py`), so the PC can be used while somebody plays, and several phones can play at once. A Steam that is already running does not pass that on to X11 games: put `jff msg run-on-seat auto %command%` in the game's launch options (started at the PC, the game is as always).
- In a browser: `https://PC:5000/` opens the PC's apps and games on a virtual monitor of their own, live, with the mouse, the keyboard, a gamepad and the sound (`web_screen.py`, `static/web`). Run `jfremote pair` and type the code it shows (the browser warns about the certificate the first time, `pair` prints its fingerprint), then allow the menu for that browser. Leaving minimizes the windows on the PC, coming back finds them. The picture is AV1 or H.265 where the computer's graphics chip decodes that and the PC's encodes it, else H.264. It needs a browser with WebCodecs and a jff with `output-stream`.
- Windows for the app: `GET /api/windows`, `POST /api/windows/<id>/focus`, and `/ws/windows`, which streams the window list and live thumbnails (jff's `window-thumbnail`, sent as JPEG) only while a client keeps it open.
- Gaming Mode: `/ws/game/<window id>` (needs the control permission) relays jff's `window-stream` as H.264, H.265 or AV1 (GPU VAAPI, or x264 as H.264 when there is no VAAPI) to the app over the same pinned TLS (or Bluetooth) link. Query: `w`, `h` (box the picture fits), `fps` (up to 144, also the refresh rate of a monitor that is made for the phone), `bitrate` (kbps), `codec` (`auto`, `vaapi`, `x264`), `video` (what the app can decode, the best first, such as `av1,hevc,h264`: it gets the first one the PC's GPU can encode, and H.264 without it or with an older jff), `hdr` (the peak in cd/m² of a phone that shows HDR: what is on an HDR monitor comes as 10-bit PQ in BT.2020, H.265 or AV1 only). `/ws/play/<game>` with `hdr` makes the game's own monitor an HDR one and starts the game with `PROTON_ENABLE_WAYLAND=1 PROTON_ENABLE_HDR=1 DXVK_HDR=1`. A Steam that is already running does not pass that on: put `PROTON_ENABLE_WAYLAND=1 PROTON_ENABLE_HDR=1 DXVK_HDR=1 %command%` in the game's launch options. The first message is JSON with the picture's size, encoder and `video`; every following binary message is one jff frame (`[u32 len][u32 flags][u16 w][u16 h][u64 pts_us]` big endian, flag 1 = keyframe, 2 = end, then the access unit). The app sends the text `keyframe` when it lost a frame and needs a new start. `{"pointer_locked": true}` comes when the game takes hold of the pointer (it needs a jff that says so), for the app to send how a mouse moves instead of where it is. With `cursor=1` the cursor comes as a picture whenever it changes (jff's `cursor-image`), so the phone draws it itself, without waiting for the video. jfremote holds one jff IPC connection per stream, so jff stops encoding when the phone goes. Private apps' windows are never streamed. When the link to the phone is too slow for the bitrate, the picture gets a lower one and gets it back once the link is clear (`stream_rate.py`, it needs a jff that says `live_bitrate`).
- Phone notifications: `POST /api/phone_notification` (the control permission) takes `{"app", "title", "text"}` and shows it on the desktop with `notify-send`, which jfconnect's notification service posts for each notification on the phone. `icon` (the sender's photo or the app's icon) and `picture` (a photo in the message) are optional, PNG or JPEG in URL-safe base64, up to 48 KB and 1024 pixels a side; one that is not is left out. The text is cleaned (control characters and text-direction tricks removed, length cut), a phone may show 30 a minute (429 after that), and the text is neither stored nor logged. The pictures are kept in `~/.local/share/jfremote/notification-pictures` (only your user can read it) for the desktop's history, and deleted after 7 days. `phone_notifications = false` in the ini refuses them all (403); the phone has its own switch in Settings.
- Notes: `POST /api/notes/sync` (the control permission) syncs the notes of jfshell's Notes plugin, read from its database. The phone sends `{"since": number, "changes": [...]}` and gets `{"cursor", "full", "notes", "deleted"}`: everything changed after `since`, with `cursor` to ask from next time. A change has an `op` (its own id, so one that is sent twice is made once), the note's `uid`, `base` (the `changed` the phone last saw), what it changes (`title`, `text`, `pinned`, `trashed`, the reminder fields) and `was`, the texts before. A text changed on both sides is merged line by line, and where that cannot be done the phone's version becomes a second note. `/ws` sends `{"notes": number}` when a note changed, and `GET /api/notes/images/<name>` gives the images. `phone_notes = false` in the ini turns it off.
- Window sound: `/ws/audio/<window id>` (needs the control permission) sends the sound of one window as raw PCM (`{"audio": {rate, channels, format}}` first, then binary messages of 16 bit little endian interleaved samples, 48 kHz stereo, about 10 ms each; nothing while the window is silent). With `codec=opus` it comes as Opus instead (`opus_sound.py`, with the PC's `libopus`): 160 kbit/s in place of 1536, and with `channels=6` or `8` as 5.1 or 7.1. A game only plays surround on an output that has it, so `/ws/play/<game>?sound=6` (or `8`) makes one, called `jfremote`, starts the game with `PULSE_SINK=jfremote` and takes it away when the phone is done: the PC itself is silent meanwhile. A Steam that is already running does not pass that on: put `PULSE_SINK=jfremote %command%` in the game's launch options (without that output it plays on the PC as always). `jfremote_audio.py` records the window's PipeWire/PulseAudio streams with `parec --monitor-stream`, found by the window's pid (a browser's sound comes from a child process, so its parents are looked at too) or, failing that, by `app_id`. The pid jff reports for an X11 window is xwayland-satellite's (or the nested Xwayland's), so for those the X server is asked who owns the window (X-Resource, over the socket in `/tmp/.X11-unix`, the window is found by its `app_id` and title) and the sound of that process is used. A window of a nested Xwayland (`jff msg nested-x`) is a whole X server of its own, so the sound of every app connected to that server is the window's. Needs `pactl` and `parec`. Try it with `python jfremote_audio.py <pid> [app_id] [title] --record`; for an X11 window it also prints which process the X server named. Private apps' windows are never captured.
- View mode: the `window_pointer` websocket command (`[window id, fx, fy]`, fractions of the window's width and height from its top left) puts the pointer at that point of the window, looked up in jff's window list (at most every 0.5 s) so a window that moved is still hit. The app follows it with `click_button` and `scroll`; scroll and held buttons wait until jff has handled the moves sent before them. The real pointer of the PC moves: the window has to be visible, and a mouse in use at the same time fights the phone.
- Speed test: `GET /api/speed?seconds=5` (the control permission, at most 10 seconds) sends data as fast as the network takes it, for jftv's network test.
- Theme: the app draws itself in the colours of jff (`jff msg theme`, set in the `theme { mode "dark"; dark { … }; light { … } }` block of its config). `jff_theme.py` asks jff for them when a phone connects and every 2 seconds after that, and `/ws` sends `{"theme": …}` when they changed (`null` from a jff too old to have a theme, the app uses its own colours then). The colours are `base`, `surface`, `raised`, `border`, `text`, `text-dim`, `accent`, `on-accent`, `success`, `warning` and `error`.
- Send to phone: `/ws/game/<window id>` with `phone_scale=2` moves the window onto a virtual monitor as big as the phone's picture (jff's `output create`), maximized (fullscreen with `phone_full=1`, for games) and drawn at that scale, and streams it from there. The PC's monitors are free meanwhile. The window goes back as it was (maximized, fullscreen, minimized) when the phone sends `phone_screen_end`, a few seconds after its stream closed, or on the next start when jfremote was killed. A floating window keeps its size but may land at another place. A window in a tiling container is refused. A jff whose `output-scale` does not work on virtual monitors gets a smaller monitor, and the picture is less sharp.
- Direct touch: the `window_touch` websocket command (`[window id, phone time in ms, [[phase, finger, fx, fy], ...]]`, phase `down`, `move` or `up`, positions as in `window_pointer`) puts the phone's fingers on the window as real touches, through jff's `ext_virtual_touch_v1` (`virtual_touch.py`, no extra package). Every message is one frame, `window_touch_cancel` takes the fingers away without a tap. The window's place is read when the first finger lands and kept until the last one lifts. The answer to `get_config_value` says in `window_touch` whether the running jff has the protocol. Like with `window_pointer`, the window has to be visible.
- Output scale: the app can ask for bigger (or smaller) monitors while it is connected, see below.
- Panels: the app can ask for the PC's panels and bars to be hidden while it is connected, see below.
- Opens streaming sites in the browser, runs the scripts in `scripts/`, receives files of any size from the phone (the share sheet, the Commands screen) into `~/Downloads`, or the folder set in the app or by `upload_dir`. They come in pieces over `POST /api/upload` (`uploads.py`) and go straight to the disk, under a hidden name until the file is whole; a file the PC has no space for is refused before it is sent.

## Setup

Needs Python 3.11+, a running jff, `python-evdev` with write access to `/dev/uinput`, GTK 4 (PyGObject)
and `pactl` or `amixer`.

1. `pip install -r requirements.txt`
2. Put a token in `~/.config/jfremote/config.ini`:

   ```
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   ```toml
   local_network_range = "192.168.1.0/24"   # empty: the network of this PC
   api_token = "the token"
   ```

3. `python jfremote.py`, then allow the port, for example `sudo ufw allow from 192.168.1.0/24 to any port 5000`.
   It is for TCP and UDP: the video of games goes over UDP, where bad Wi-Fi freezes it less (`video_link.py`). With UDP blocked it takes the websocket.
4. In the app's Settings: the PC address, port 5000 and the same token.
5. For gyro and touchpad, once: allow `/dev/uhid`, then start jfremote again. Without it they are left out, all else works.

   ```
   sudo cp config/60-jfremote.rules /etc/udev/rules.d/
   sudo udevadm control --reload
   sudo modprobe uhid
   sudo udevadm trigger --name-match=uhid
   ```

6. To have it run by itself from every login on, as a systemd service of your user:

   ```
   python jfremote.py service on
   ```

   Then `python jfremote.py restart` restarts it, after an update for example, and `journalctl --user -u jfremote -f` shows what it says. What was opened from the phone stays open. `service off` takes it away. The service runs this copy of jfremote with this Python: run `service on` again when one of them moves.

Every request needs `Authorization: Bearer <token>` (only `/static/` is open), and the websocket
refuses phones outside `local_network_range`.

## Configuration

The configuration is read from `~/.config/jfremote/config.ini`:

| key                              | meaning                                               |
| -------------------------------- | ----------------------------------------------------- |
| `api_token`                      | the token the app sends                               |
| `local_network_range`            | the network phones may connect from, or a list of them: `["192.168.0.0/24", "192.168.1.0/24"]` (empty: the network of this PC). What is chosen in jfshell's panel goes before it, without a restart (`networks.json` next to the paired phones) |
| `temporary_cursor_size`          | cursor size while you move the pointer from the phone (the app's Settings can choose another, it is asked for on every connect) |
| `touchpad_speed`, `scroll_speed` | sent to the app                                       |
| `upload_dir`                     | folder for files sent from the phone (default `~/Downloads`; the app's Settings can choose another) |
| `upload_roots`                   | the only places a phone may write files in, the folder it chooses included (default: the upload folder only; the `scripts/` folder is never accepted) |
| `output_scale_restore_delay`      | seconds to wait after the last phone disconnects before the monitors go back to their scale and the hidden panels come back (default 3, 0: at once) |
| `bluetooth`                       | `true`: phones can also connect over Bluetooth (default off), see Bluetooth below |
| `admin_port`                      | port of the admin page on 127.0.0.1 (default: the server's port + 1, `0`: no admin page), see Admin page below |

## Menu permission

The app's Menu screen (applications, Steam games, commands, monitors and the cards of `menu.json`, with
the links they open) is a permission of its own, **off for every phone** until you allow it, on top of
view/control. A phone needs control access *and* the menu. Phones paired before this existed have it off.

- `python jfremote.py menu <id or name> on|off` (`devices` shows the state in its MENU column).
- The admin page has a Menu check box per phone, and the jfshell panel plugin a "Menu per Phone" list.

Without it the server answers 403 ("menu access is off for this device") on `/api/menu`, `/api/apps`,
`/api/games`, `/ws/play`, `/ws/screen`, `/api/steam`, `/scripts`, `/launch_app` and `/api/monitors...`, and refuses the websocket commands
`execute_script`, `open_steam_game`, `open_url`, `open_custom_url` and `get_clipboard` (reading the PC's
clipboard is the menu's Clipboard card). A change applies at once, also to a phone that is connected.
Sending text *to* the PC clipboard (`set_clipboard`) is not part of the menu: the viewer, share and voice
input use it.

## Admin page

`python jfremote.py admin` opens a page in your browser to see and manage the paired phones: the list
(name, access, last seen, last address), revoke, switch a phone between view and control, add a phone
with a QR code (one-time code, countdown, and a message when the phone has paired) and the tail of
`auth.log`. It does what `devices`, `revoke`, `access` and `pair` do on the command line, and a change
shows at once in the running server.

- It listens on `127.0.0.1:admin_port` only, a port of its own. A phone cannot reach it, not over the network and not over Bluetooth (the Bluetooth link only forwards to the main port).
- `admin` prints and opens a link with a token. The token works once and is swapped for a session cookie (HttpOnly, SameSite=Strict); run `admin` again for a new link. Requests must come from 127.0.0.1 with the page's own Host and Origin, and every change carries the session's CSRF token.
- A pairing opened here replaces one that `pair` has open, and the other way round.
- The link is kept in `~/.local/share/jfremote/admin.json` while the server runs.

## Certificate

The server's certificate is made on the first run (valid 10 years) and phones pin its fingerprint. If
`key.pem` may have leaked, `python jfremote.py rotate-cert --yes` makes a new one and revokes every
paired phone (without `--yes` it only says what would happen). Restart jfremote, then pair the phones again.

A device may have 2 game streams and 2 audio streams open at once; a third is refused.

## Bluetooth

With `bluetooth = true` in `config.ini` a phone can connect over Bluetooth instead of the network,
for a PC that has no Wi-Fi in common with the phone, or none at all.

- Bluetooth is only a pipe: jfremote registers a serial service (RFCOMM, UUID `4a8f1c52-6b0e-4d3a-9c57-2e1d7a0b9f36`) with BlueZ and pipes every connection to its own HTTPS port. TLS with the pinned certificate, the pairing code and the tokens work exactly as they do on the network, so devices paired over Wi-Fi keep working and nothing is weaker.
- The phone must be **paired with the PC in the Bluetooth settings of both** first; the service asks for an authenticated link, so a device that is not paired cannot connect. Pair it once, trust it, and it stays.
- `python jfremote.py pair` puts the adapter's Bluetooth address in the QR (`bt=`); the app's "Bluetooth" connection uses it. With no network at all the QR's host is that address.
- Needs `bluetoothd` running and PyGObject (already a requirement). jfremote talks to BlueZ over the system D-Bus, which a logged-in user may do by default. If BlueZ restarts, restart jfremote.
- Every phone connects from an address of its own in `127.77.0.0/16` (seen in `auth.log` instead of an IP), so a phone that is locked out for wrong tokens does not lock out the others. They are accepted whatever `local_network_range` says: only a program on this PC can use such an address. With `bind_address` set to a LAN address the phones share the PC's own address instead.
- Bluetooth is slower than Wi-Fi (about 1-2 Mbit/s): the touchpad, keys and commands are fine, window thumbnails and file uploads take longer. Every connection of the app (control, windows, requests) is its own Bluetooth link; at most 16 at a time.

## Output scale

In the app's Settings, "Scale the PC's monitors while connected" asks the server (`set_output_scale`,
0.5 to 4) to draw every lit monitor at that scale, which makes everything bigger to read from the
couch. The server puts the monitors back when the phone disconnects: the app is closed or goes to
the background, or the connection is lost.

- Needs a jff with the `output-scale` command. It changes the scale without lighting the monitor again, so the screen stays on and nothing moves to another monitor.
- The scales the monitors have when the server starts are stored before any phone can connect. They are read again when a phone asks while no phone holds a scale, in case you changed one by hand in between, and that is what the monitors go back to.
- With two phones the last request wins; when it leaves, the other phone's scale is applied.
- What was changed is kept in `~/.local/share/jfremote/output_scales.json` until it is put back, so a server that was killed (`kill -9`, a crash) puts the monitors back the next time it starts. A normal stop puts them back at once.
- jff forgets a scale set this way when it reloads its config; the monitors then have the scale of the config until the phone asks again (it does on every connect).
- A phone that drops off wifi without closing the connection is only noticed when the connection times out.

## Hidden panels

In the app's Settings, "Hide the PC's panels while connected" asks the server (`set_hide_layers`) to
run jff's `layer-all hide`: every panel, bar and launcher is hidden and the windows take the room
their exclusive zones held. When the last phone that asked disconnects (the app is closed or goes to
the background, or the connection is lost) the server runs `layer-all unhide`, after
`output_scale_restore_delay` seconds.

- Needs a jff with the `layer-all` command. It is refused while the session is locked.
- Only panels that are mapped when the phone connects are hidden; the app asks again on every connect.
- With two phones the panels come back when the last one has gone.
- A marker, `~/.local/share/jfremote/layers_hidden`, stays while the panels are hidden, so a server that was killed (`kill -9`, a crash) brings them back the next time it starts. A normal stop brings them back at once.

## Menu cards

`~/.config/jfremote/menu.json` is the list the app shows in its menu: `name`, `icon` (a URL or `/static/...`), `url` and an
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
- jfremote only talks to a jff (and jfshell) that runs as **your own user**. After connecting, and
  before sending anything, it asks the kernel who is on the other end of the socket (`SO_PEERCRED`)
  and drops the connection if it is another user. jff's own socket is mode 0600 in
  `$XDG_RUNTIME_DIR`, so a genuine jff always passes; the check matters where the socket is looked
  for in `/tmp` (jff and jfremote both fall back to it when `$XDG_RUNTIME_DIR` is unset), where
  anybody could otherwise leave a file named `jff.*.sock` and be handed the phone's pointer moves,
  window lists and stream requests, or the model, IP and MAC of every connected phone (the jfshell
  update). Set `JFF_SOCKET` for an unusual place; the check applies there too.
- Gaming Mode uses jff's `window-stream` only in its IPC form (`format=framed`, one connection per
  stream) and relays it over jfremote's own pinned-TLS, paired-device link. It never uses jff's
  `ws=` WebSocket server: that is a separate, token-protected network endpoint of jff (loopback only
  unless an address is given) and not something jfremote needs, so leave it off.
