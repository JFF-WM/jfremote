const NOTCH = 100; // pixels of a wheel event that make one notch
const LINE = 33;

const PAD = {
  0: "BTN_SOUTH", 1: "BTN_EAST", 2: "BTN_WEST", 3: "BTN_NORTH", 4: "BTN_TL", 5: "BTN_TR",
  8: "BTN_SELECT", 9: "BTN_START", 10: "BTN_THUMBL", 11: "BTN_THUMBR", 16: "BTN_MODE",
};

/** The mouse, the keyboard and a gamepad of this computer, sent to the PC. */
export class Input {
  constructor(area, picture, url, { locked }) {
    this.area = area;
    this.picture = picture;
    this.url = url;
    this.running = false;
    this.socket = null;
    this.at = null; // where the pointer goes next
    this.turn = [0, 0]; // relative motion not sent yet
    this.wheel = [0, 0];
    this.pads = new Map(); // index -> what was sent last

    area.addEventListener("pointermove", (event) => this.moved(event));
    area.addEventListener("pointerdown", (event) => this.pressed(event, true));
    area.addEventListener("pointerup", (event) => this.pressed(event, false));
    area.addEventListener("pointercancel", () => this.release());
    area.addEventListener("contextmenu", (event) => event.preventDefault());
    area.addEventListener("wheel", (event) => this.scrolled(event), { passive: false });
    addEventListener("keydown", (event) => this.key(event, true), true);
    addEventListener("keyup", (event) => this.key(event, false), true);
    addEventListener("blur", () => this.release());
    document.addEventListener("pointerlockchange", () => locked(document.pointerLockElement === area));
  }

  start() {
    if (this.running) return;
    this.running = true;
    this.connect();
    requestAnimationFrame(() => this.tick());
  }

  stop() {
    this.release();
    this.running = false;
    document.exitPointerLock?.();
    this.socket?.close();
    this.socket = null;
    this.pads.clear();
  }

  connect() {
    const socket = new WebSocket(this.url);
    this.socket = socket;
    socket.onopen = () => this.send("client_info", [{ mode: "browser", transport: "network" }]);
    socket.onmessage = ({ data }) => {
      const { rumble } = JSON.parse(data);
      if (rumble) this.vibrate(...rumble);
    };
    socket.onclose = () => {
      if (this.running && this.socket === socket) setTimeout(() => this.running && this.socket === socket && this.connect(), 1000);
    };
  }

  send(command, args = []) {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify({ command, args }));
  }

  lock() {
    const asked = this.area.requestPointerLock({ unadjustedMovement: true });
    asked?.catch(() => this.area.requestPointerLock());
  }

  get lockedNow() {
    return document.pointerLockElement === this.area;
  }

  ours(event) {
    return this.running && !event.target.closest?.("#bar");
  }

  moved(event) {
    if (!this.ours(event)) return;
    if (this.lockedNow) {
      this.turn[0] += event.movementX;
      this.turn[1] += event.movementY;
      return;
    }
    const box = this.picture.getBoundingClientRect();
    this.at = [(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height].map((n) => Math.min(1, Math.max(0, n)));
  }

  pressed(event, down) {
    if (!this.running || (down && !this.ours(event))) return;
    event.preventDefault();
    if (down) {
      this.area.setPointerCapture?.(event.pointerId);
      this.moved(event);
    }
    this.flush();
    this.send("screen_button", [event.button, down]);
  }

  scrolled(event) {
    if (!this.ours(event)) return;
    event.preventDefault();
    const by = event.deltaMode === 1 ? LINE : event.deltaMode === 2 ? innerHeight : 1;
    [event.deltaX, event.deltaY].forEach((delta, axis) => {
      this.wheel[axis] += (delta * by) / NOTCH;
      const notches = Math.trunc(this.wheel[axis]);
      if (!notches) return;
      this.wheel[axis] -= notches;
      this.flush();
      this.send("scroll", [axis ? (notches > 0 ? "down" : "up") : notches > 0 ? "right" : "left", Math.abs(notches)]);
    });
  }

  key(event, down) {
    if (!this.running || !event.code) return;
    event.preventDefault();
    event.stopPropagation();
    if (!event.repeat) this.send("key_event", [event.code, down]); // the PC repeats a held key itself
  }

  release() {
    if (this.running) this.send("release_keys");
  }

  flush() {
    if (this.at) this.send("screen_pointer", this.at);
    this.at = null;
    const [x, y] = this.turn.map(Math.trunc);
    if (x || y) {
      this.turn[0] -= x;
      this.turn[1] -= y;
      this.send("mouse_rel", [x, y].map((n) => Math.max(-2000, Math.min(2000, n))));
    }
  }

  tick() {
    if (!this.running) return;
    this.flush();
    for (const pad of navigator.getGamepads?.() || []) if (pad?.connected) this.pad(pad);
    requestAnimationFrame(() => this.tick());
  }

  pad(pad) {
    const down = pad.buttons.map((button) => button.pressed);
    const stick = (n) => Math.round((pad.axes[n] || 0) * 32767);
    const trigger = (n) => Math.round((pad.buttons[n]?.value || 0) * 255);
    const state = [stick(0), stick(1), stick(2), stick(3), trigger(6), trigger(7), (down[15] || 0) - (down[14] || 0), (down[13] || 0) - (down[12] || 0)];
    const before = this.pads.get(pad.index);
    this.pads.set(pad.index, { down, state });
    if (!before) return;
    for (const [n, name] of Object.entries(PAD)) if (!!down[n] !== !!before.down[n]) this.send("gamepad_button", [name, down[n] ? 1 : 0]);
    if (state.some((value, n) => value !== before.state[n])) this.send("gamepad_state", state);
  }

  vibrate(strong, weak, ms) {
    for (const pad of navigator.getGamepads?.() || []) {
      if (!pad || !this.pads.has(pad.index)) continue;
      const motors = pad.vibrationActuator;
      if (!strong && !weak) motors?.reset?.();
      else motors?.playEffect?.("dual-rumble", { duration: Math.min(ms, 5000), strongMagnitude: strong / 255, weakMagnitude: weak / 255 })?.catch?.(() => {});
    }
  }
}
