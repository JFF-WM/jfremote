/** The sound of the window in front, from `/ws/audio`. */
export class Speaker {
  constructor(wss, blocked) {
    this.wss = wss;
    this.blocked = blocked;
    this.on = true;
    this.window = null;
    this.socket = null;
    this.context = null;
    this.node = null;
  }

  listen(id) {
    if ((id ?? null) === this.window) return;
    this.window = id ?? null;
    this.connect();
  }

  toggle() {
    this.on = !this.on;
    this.connect();
    return this.on;
  }

  connect() {
    this.socket?.close();
    this.socket = null;
    this.node?.disconnect();
    this.node = null;
    if (!this.on || this.window === null) return;
    const socket = new WebSocket(this.wss(`/ws/audio/${this.window}`));
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    socket.onmessage = async ({ data }) => {
      if (this.socket !== socket) return;
      if (typeof data !== "string") return this.node?.port.postMessage(data, [data]);
      const { audio } = JSON.parse(data);
      if (audio) await this.play(socket, audio).catch(this.blocked);
    };
  }

  async play(socket, { rate, channels }) {
    if (this.context?.sampleRate !== rate) {
      await this.context?.close();
      this.context = new AudioContext({ sampleRate: rate, latencyHint: "interactive" });
      await this.context.audioWorklet.addModule("/static/web/sound.js");
    }
    this.context.resume();
    if (this.socket !== socket) return;
    this.node = new AudioWorkletNode(this.context, "sound", { numberOfInputs: 0, outputChannelCount: [channels], processorOptions: { channels } });
    this.node.connect(this.context.destination);
  }
}
