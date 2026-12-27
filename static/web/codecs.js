/** Finds the first unit in `data` for which `wanted` says yes, behind an Annex-B start code. */
function unit(data, wanted) {
  for (let i = 0; i + 6 < data.length; i++) {
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1 && wanted(data[i + 3])) return data.subarray(i + 3);
  }
  return null;
}

const hex = (byte) => byte.toString(16).padStart(2, "0");

function h264(data) {
  const sps = unit(data, (head) => (head & 31) === 7);
  return sps && `avc1.${hex(sps[1])}${hex(sps[2])}${hex(sps[3])}`;
}

function hevc(data) {
  const nal = unit(data, (head) => ((head >> 1) & 63) === 33);
  if (!nal) return null;
  // without the bytes that keep start codes out of it
  const sps = [];
  for (let i = 2, zeros = 0; i < nal.length && sps.length < 13; i++) {
    if (zeros >= 2 && nal[i] === 3) zeros = 0;
    else {
      zeros = nal[i] === 0 ? zeros + 1 : 0;
      sps.push(nal[i]);
    }
  }
  if (sps.length < 13) return null;
  let fits = 0; // the compatibility flags, the first one is the lowest bit
  for (let n = 0; n < 32; n++) if (sps[2 + (n >> 3)] & (0x80 >> (n & 7))) fits += 2 ** n;
  const limits = sps.slice(6, 12);
  while (limits.length && !limits.at(-1)) limits.pop();
  const profile = ["", "A", "B", "C"][sps[1] >> 6] + (sps[1] & 31);
  const level = (sps[1] & 32 ? "H" : "L") + sps[12];
  return ["hev1", profile, fits.toString(16), level, ...limits.map((byte) => byte.toString(16))].join(".");
}

function av1(data) {
  for (let at = 0; at < data.length; ) {
    const head = data[at++];
    if (head & 4) at++;
    let size = 0;
    if (head & 2) for (let shift = 0, more = true; more && shift < 35; shift += 7) {
      more = (data[at] & 128) !== 0;
      size += (data[at++] & 127) * 2 ** shift;
    }
    else size = data.length - at;
    if (((head >> 3) & 15) === 1) return sequence(data.subarray(at, at + size));
    at += size;
  }
  return null;
}

/** The start of an AV1 sequence header. jff makes 8 bits for what is no HDR. */
function sequence(data) {
  let at = 0;
  const bits = (count) => {
    let value = 0;
    for (; count > 0; count--, at++) value = value * 2 + ((data[at >> 3] >> (7 - (at & 7))) & 1);
    return value;
  };
  const profile = bits(3);
  bits(1);
  let level, tier = 0;
  if (bits(1)) level = bits(5);
  else {
    if (bits(1)) {
      bits(64);
      if (bits(1)) {
        let zeros = 0;
        while (zeros < 32 && !bits(1)) zeros++;
        bits(zeros);
      }
      if (bits(1)) bits(47);
    }
    bits(1 + 5 + 12);
    level = bits(5);
    if (level > 7) tier = bits(1);
  }
  return `av01.${profile}.${String(level).padStart(2, "0")}${tier ? "H" : "M"}.08`;
}

const FORMATS = { h264, hevc, av1 };

/** The codec string of a keyframe, from its sequence parameters: what WebCodecs asks for. */
export const codecOf = (data, video = "h264") => FORMATS[video]?.(data) ?? null;

// the best first, in what the PC may make of 2560x1440 at 60
const BETTER = { av1: "av01.0.12M.08", hevc: "hev1.1.6.L153.B0" };

/** What the graphics chip of this computer decodes, the best first. On the processor H.264 costs least. */
export async function decodable(width, height, refused = new Set()) {
  const found = [];
  for (const [video, codec] of Object.entries(BETTER)) {
    if (refused.has(video)) continue;
    try {
      const { supported } = await VideoDecoder.isConfigSupported({ codec, codedWidth: width, codedHeight: height, hardwareAcceleration: "prefer-hardware" });
      const { powerEfficient } = await navigator.mediaCapabilities.decodingInfo({
        type: "file",
        video: { contentType: `video/mp4; codecs="${codec}"`, width, height, framerate: 60, bitrate: 15_000_000 },
      });
      if (supported && powerEfficient) found.push(video);
    } catch { /* it does not know the name */ }
  }
  return [...found, "h264"];
}
