import { decodable } from "./codecs.js";
import { Picture } from "./picture.js";
import { Input } from "./input.js";
import { Speaker } from "./speaker.js";

const $ = (id) => document.getElementById(id);
const wss = (path) => `wss://${location.host}${path}`;

let tab = "games";
let lists = {};
let watching = null; // the open Screen
let speaker = null;
const refused = new Set(); // video formats that turned out not to work here

function view(name) {
  for (const id of ["pair", "blocked", "home", "screen"]) $(id).hidden = id !== name;
}

async function api(path, body) {
  const options = body && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const reply = await fetch(path, options);
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(data.error || `The PC answered ${reply.status}`);
  return data;
}

function blocked(title, text) {
  $("blockedtitle").textContent = title;
  $("blockedtext").textContent = text;
  view("blocked");
}

async function start() {
  let session;
  try {
    session = await api("/web/session");
  } catch (error) {
    return blocked("The PC does not answer", error.message);
  }
  if (!session.paired) return view("pair");
  if (!session.control) return blocked("This browser may only watch", `Pair it again without --view-only. It is called "${session.name}" on the PC.`);
  if (!session.menu) return blocked("Allow the menu for this browser", `On the PC, run: jfremote menu "${session.name}" on, or switch it on in the admin page.`);
  if (!("VideoDecoder" in window)) return blocked("This browser cannot show the picture", "It has no WebCodecs. Chrome, Edge, Brave, Safari and Firefox on a computer have it when they are up to date.");
  view("home");
  show("games");
}

function browserName() {
  const agent = navigator.userAgent;
  const name = [["Edg/", "Edge"], ["OPR/", "Opera"], ["Firefox/", "Firefox"], ["Chrome/", "Chrome"], ["Safari/", "Safari"]].find(([key]) => agent.includes(key));
  const system = [["Android", "Android"], ["iPhone", "iPhone"], ["iPad", "iPad"], ["Windows", "Windows"], ["Mac OS", "Mac"], ["CrOS", "ChromeOS"], ["Linux", "Linux"]].find(([key]) => agent.includes(key));
  return `${name ? name[1] : "Browser"} on ${system ? system[1] : "a computer"}`;
}

$("pairform").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("pairerror").textContent = "";
  try {
    const code = $("code").value.toUpperCase().replace(/[^0-9A-Z]/g, "");
    await api("/pair", { code, name: browserName(), browser: true });
    $("code").value = "";
    start();
  } catch (error) {
    $("pairerror").textContent = error.message;
  }
});
$("again").addEventListener("click", start);

// --- what can be opened -------------------------------------------------------------------------

function played(game) {
  const hours = Math.floor(game.minutes / 60);
  return hours ? `${game.store} · ${hours} h` : game.store;
}

async function show(name) {
  tab = name;
  for (const button of document.querySelectorAll("nav button")) button.classList.toggle("on", button.dataset.tab === name);
  if (!lists[name]) {
    $("list").replaceChildren();
    $("listnote").textContent = "Loading…";
  }
  try {
    const found = await api(name === "games" ? "/api/games" : "/api/apps");
    if (name === "games") found.sort((a, b) => b.running - a.running || b.last_played - a.last_played || a.name.localeCompare(b.name));
    lists[name] = found;
  } catch (error) {
    if (tab === name) $("listnote").textContent = error.message;
    return;
  }
  if (tab === name) draw();
}

function draw() {
  const words = $("search").value.trim().toLowerCase();
  const items = (lists[tab] || []).filter((item) => item.name.toLowerCase().includes(words));
  $("list").className = tab;
  $("listnote").textContent = items.length ? "" : words ? "Nothing with that name" : `No ${tab} found on the PC`;
  $("list").replaceChildren(...items.map(tile));
}

function tile(item) {
  const button = document.createElement("button");
  button.className = "tile";
  const art = document.createElement("span");
  art.className = "art";
  art.textContent = item.name.slice(0, 1).toUpperCase();
  const icon = tab === "apps" ? `/app_icon/${encodeURIComponent(item.icon)}` : item.icon;
  const source = icon || item.cover;
  if (source) {
    const image = new Image();
    image.loading = "lazy";
    image.alt = "";
    if (icon) image.className = "icon";
    image.onload = () => art.firstChild.replaceWith("");
    image.onerror = () => image.remove();
    image.src = source;
    art.append(image);
  }
  if (item.running) {
    const running = document.createElement("span");
    running.className = "running";
    running.textContent = "Continue";
    art.append(running);
  }
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = item.name;
  button.append(art, name);
  if (tab === "games") {
    const store = document.createElement("span");
    store.className = "store";
    store.textContent = played(item);
    button.append(store);
  }
  button.addEventListener("click", () => (tab === "games" ? open({ game: item }) : open({ app: item.command })));
  return button;
}

for (const button of document.querySelectorAll("nav button")) button.addEventListener("click", () => show(button.dataset.tab));
$("search").addEventListener("input", draw);
$("empty").addEventListener("click", () => open({}));
$("back").addEventListener("click", () => enter());

// --- the screen ---------------------------------------------------------------------------------

/** One virtual monitor of the PC: its picture, and what is opened on it. */
class Screen {
  constructor({ game }) {
    this.game = game;
    this.waiting = []; // apps to open once it is there
    this.over = false;
    this.window = null;
    this.picture = new Picture($("picture"), () => this.send("keyframe"), (video) => {
      refused.add(video);
      this.socket.close(); // and again, without it
    });
    this.size();
    this.connect();
    this.status(game ? `Starting ${game.name}…` : "Starting…");
  }

  size() {
    const dense = Math.max(1, window.devicePixelRatio || 1);
    const box = document.fullscreenElement ? screen : { width: innerWidth, height: innerHeight };
    let width = box.width * dense;
    let height = box.height * dense;
    const fit = Math.min(1, 2560 / Math.max(width, height));
    this.width = Math.round(width * fit);
    this.height = Math.round(height * fit);
    // a game draws every pixel of it, apps get the size of the text here
    this.scale = this.game ? 100 : Math.max(100, Math.min(300, Math.round(dense * fit * 100)));
  }

  async connect() {
    const video = await decodable(this.width, this.height, refused);
    if (this.over) return;
    const query = new URLSearchParams({ w: this.width, h: this.height, scale: this.scale, video });
    if (this.game) query.set("game", this.game.id);
    const socket = new WebSocket(wss(`/ws/screen?${query}`));
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    socket.onmessage = ({ data }) => {
      if (this.socket !== socket) return;
      if (typeof data === "string") this.told(JSON.parse(data));
      else {
        this.picture.frame(data);
        if (!this.game || this.window) this.status("");
      }
    };
    socket.onclose = () => {
      if (this.over || this.socket !== socket) return;
      this.status("The connection was lost, trying again…");
      setTimeout(() => this.again(), 1500);
    };
  }

  async again() {
    const session = await api("/web/session").catch(() => null); // null: still no connection
    if (this.over) return;
    if (session && !session.menu) {
      leave();
      start();
    } else this.connect();
  }

  told(message) {
    if (message.stream) {
      this.picture.restart(message.stream.video);
      this.waiting.splice(0).forEach((app) => this.send(`open ${app}`));
    }
    if ("window" in message) {
      this.window = message.window;
      if (this.game) this.status(this.window ? "" : `Starting ${this.game.name}…`);
      document.title = this.window?.title || "jfremote";
      speaker?.listen(this.window?.id);
    }
    if (message.notice) note(message.notice);
    if (message.ended) leave(`${this.game?.name || "The game"} was closed`);
    if (message.error) leave(message.error);
  }

  open(app) {
    if (this.socket?.readyState === WebSocket.OPEN && this.picture.shown) this.send(`open ${app}`);
    else this.waiting.push(app);
  }

  send(text) {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(text);
  }

  status(text) {
    if ($("status").textContent !== text) $("status").textContent = text;
  }

  close() {
    this.over = true;
    this.send("leave");
    this.socket?.close();
    this.picture.close();
  }
}

const input = new Input($("screen"), $("picture"), wss("/ws"), {
  locked: (on) => ($("lock").textContent = on ? "Free the mouse (hold Esc)" : "Lock the mouse"),
});

/** Bring the screen to the front, in fullscreen where the browser lets it. */
async function enter() {
  view("screen");
  if (!document.fullscreenElement) await fullscreen(true);
  input.start();
  watching?.picture.fit();
}

async function open({ game, app }) {
  if (watching && (game || watching.game)) {
    watching.close();
    watching = null;
  }
  speaker ||= new Speaker(wss, () => ($("sound").textContent = "Sound: blocked"));
  await enter();
  watching ||= new Screen({ game });
  if (app) watching.open(app);
}

function leave(message) {
  watching?.close();
  watching = null;
  input.stop();
  speaker?.listen(null);
  document.title = "jfremote";
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  $("tools").hidden = true;
  $("back").hidden = true;
  view("home");
  lists = {};
  show(tab).then(() => message && ($("listnote").textContent = message));
}

async function fullscreen(on) {
  try {
    if (on) {
      await document.documentElement.requestFullscreen({ navigationUI: "hide" });
      // Escape, Alt+Tab and the Super key go to the PC too, where the browser has this
      await navigator.keyboard?.lock?.();
    } else await document.exitFullscreen();
  } catch { /* a phone, or a browser that asks for a click first */ }
}

let noteTimer;
function note(text) {
  $("note").textContent = text;
  $("note").hidden = false;
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => ($("note").hidden = true), 4000);
}

$("handle").addEventListener("click", () => ($("tools").hidden = !$("tools").hidden));
$("addapp").addEventListener("click", () => {
  input.stop();
  $("tools").hidden = true;
  $("back").hidden = false;
  view("home");
  show("apps");
});
$("lock").addEventListener("click", () => {
  $("tools").hidden = true;
  input.lock();
});
$("sound").addEventListener("click", () => ($("sound").textContent = `Sound: ${speaker.toggle() ? "on" : "off"}`));
$("full").addEventListener("click", () => fullscreen(!document.fullscreenElement));
$("exit").addEventListener("click", () => leave());
addEventListener("resize", () => watching?.picture.fit());
document.addEventListener("fullscreenchange", () => watching?.picture.fit());

start();
