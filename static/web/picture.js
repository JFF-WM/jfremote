const HEADER = 20;
const BEHIND = 6; // frames waiting for the decoder: more than that is a delay

/** The codec string of a keyframe, from its sequence parameters: what WebCodecs asks for. */
export function codecOf(data) {
  for (let i = 0; i + 6 < data.length; i++) {
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1 && (data[i + 3] & 31) === 7) {
      return "avc1." + [4, 5, 6].map((n) => data[i + n].toString(16).padStart(2, "0")).join("");
    }
  }
  return null;
}

/** Decodes jff's frames onto a canvas, the newest as soon as it is there. */
export class Picture {
  constructor(canvas, askKeyframe) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d", { alpha: false, desynchronized: true });
    this.ask = askKeyframe;
    this.decoder = null;
    this.setup = "";
    this.needKey = true;
    this.asked = 0;
    this.shown = false;
  }

  /** Another stream begins. */
  restart() {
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
    const codec = codecOf(data);
    if (!codec) return this.setup !== "";
    const setup = `${codec} ${width}x${height}`;
    if (setup === this.setup && this.decoder?.state === "configured") return true;
    this.stop();
    this.setup = setup;
    this.canvas.width = width;
    this.canvas.height = height;
    this.fit();
    this.decoder = new VideoDecoder({
      output: (frame) => {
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
    this.wantKey();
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
