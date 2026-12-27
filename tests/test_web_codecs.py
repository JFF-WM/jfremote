"""Tests: what static/web/codecs.js calls a video, needs node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CODECS = Path(__file__).resolve().parents[1] / "static/web/codecs.js"

# how keyframes of x264, x265 and SVT-AV1 begin, and what ffmpeg and Chrome call them
KEYFRAMES = [
    ("h264", "avc1.640020", "0000000167640020acb402802dd80880000003008000003c478c19500000000168ef3cb000000106"),
    ("hevc", "hev1.1.6.L120.90", "0000000140010c01ffff01600000030090000003000003007892809000000001420101016000000300900000030000030078a00280802d16592a4932bc05a020000003002000000781000000014401c172b462400000014e0105"),
    ("av1", "av01.0.08M.08", "12000a0b00000042a67fd9e257c80232ce9e02100085a0041020817de04005e7c040d8b3"),
    ("hevc", None, "00000001"),
    ("av1", None, ""),
    ("vp9", None, "00"),
]


@pytest.mark.skipif(not shutil.which("node"), reason="no node")
def test_codec_strings():
    script = f"""
        import {{ readFileSync }} from "fs";
        const source = readFileSync({json.dumps(str(CODECS))}, "utf8");
        const {{ codecOf }} = await import("data:text/javascript," + encodeURIComponent(source));
        const names = {json.dumps([[video, data] for video, _, data in KEYFRAMES])}
          .map(([video, data]) => codecOf(new Uint8Array(Buffer.from(data, "hex")), video));
        console.log(JSON.stringify(names));
    """
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(done.stdout) == [name for _, name, _ in KEYFRAMES]
