// Plays 16 bit samples as they come, and drops the oldest when they pile up instead of playing late.
class Sound extends AudioWorkletProcessor {
  constructor({ processorOptions: { channels } }) {
    super();
    this.channels = channels;
    this.parts = [];
    this.at = 0;
    this.frames = 0;
    this.playing = false;
    this.port.onmessage = ({ data }) => {
      const part = new Int16Array(data);
      this.parts.push(part);
      this.frames += part.length / channels;
      while (this.frames > sampleRate * 0.2) this.drop();
    };
  }

  drop() {
    this.frames -= (this.parts.shift().length - this.at) / this.channels;
    this.at = 0;
  }

  process(_, [out]) {
    if (!this.playing && this.frames < sampleRate * 0.04) return true; // a cushion first
    this.playing = true;
    for (let i = 0; i < out[0].length; i++) {
      if (!this.parts.length) { this.playing = false; break; }
      const part = this.parts[0];
      for (let c = 0; c < out.length; c++) out[c][i] = part[this.at + Math.min(c, this.channels - 1)] / 32768;
      this.at += this.channels;
      this.frames--;
      if (this.at >= part.length) { this.parts.shift(); this.at = 0; }
    }
    return true;
  }
}
registerProcessor("sound", Sound);
