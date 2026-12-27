import { codecOf } from "./codecs.js";

const HEADER = 20;
const BEHIND = 6; // frames waiting for the decoder: more than that is a delay

/** Decodes jff's frames onto a canvas, the newest as soon as it is there. */
export class Picture {
  /** `refuse(video)`: the browser said it can decode this, and does not. */
  constructor(canvas, askKeyframe, refuse) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d", { alpha: false, desynchronized: true });
    this.ask = askKeyframe;
    this.refuse = refuse;
    this.video = "h264";
    this.failed = 0; // times in a row without a picture
    this.decoder = null;
    this.setup = "";
    this.needKey = true;
    this.asked = 0;
    this.shown = false;
  }

  /** Another stream begins, of `video`: h264, hevc or av1. */
  restart(video = "h264") {
    if (video !== this.video) this.stop();
    this.video = video;
    this.failed = 0;
    this.needKey = true;
    this.shown = true;
  }

  frame(buffer) {
    const head = new DataView(buffer);
    const flags = head.getUint32(4);
    const data = new Uint8Array(buffer, HEADER);
    if (flags & 2 || !data.length) return;
    const key = (flags & 1) !== 0;
    if (key && !this.prepare(data, head.getUint16(8), head.getUint16(10))) return;
    if (this.needKey && !key) return this.wantKey();
    if (!key && this.decoder.decodeQueueSize > BEHIND) return this.wantKey();
    this.needKey = false;
    try {
      this.decoder.decode(new EncodedVideoChunk({ type: key ? "key" : "delta", timestamp: Number(head.getBigUint64(12)), data }));
    } catch {
      this.lost();
    }
  }

  prepare(data, width, height) {
    const codec = codecOf(data, this.video);
    if (!codec) {
      if (this.setup === "" && this.video !== "h264") this.giveUp();
      return this.setup !== "";
    }
    const setup = `${codec} ${width}x${height}`;
    if (setup === this.setup && this.decoder?.state === "configured") return true;
    this.stop();
    this.setup = setup;
    this.canvas.width = width;
    this.canvas.height = height;
    this.fit();
    this.decoder = new VideoDecoder({
      output: (frame) => {
        this.failed = 0;
        this.context.drawImage(frame, 0, 0, this.canvas.width, this.canvas.height);
        frame.close();
      },
      error: () => this.lost(),
    });
    this.decoder.configure({ codec, codedWidth: width, codedHeight: height, optimizeForLatency: true });
    return true;
  }

  /** The largest box of the picture's shape. */
  fit() {
    const { width, height } = this.canvas;
    const by = Math.min(innerWidth / width, innerHeight / height);
    Object.assign(this.canvas.style, {
      width: `${width * by}px`,
      height: `${height * by}px`,
      left: `${(innerWidth - width * by) / 2}px`,
      top: `${(innerHeight - height * by) / 2}px`,
    });
  }

  lost() {
    this.stop();
    if (++this.failed >= 2 && this.video !== "h264") return this.giveUp();
    this.wantKey();
  }

  giveUp() {
    this.needKey = true;
    this.failed = 0;
    this.refuse(this.video);
  }

  wantKey() {
    this.needKey = true;
    const now = performance.now();
    if (now - this.asked < 500) return;
    this.asked = now;
    this.ask();
  }

  stop() {
    if (this.decoder && this.decoder.state !== "closed") this.decoder.close();
    this.decoder = null;
    this.setup = "";
  }

  close() {
    this.stop();
    this.context.fillRect(0, 0, this.canvas.width, this.canvas.height);
  }
}
