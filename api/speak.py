"""POST /api/speak {"text", "code", "format": "mp3|ulaw8k|pcm8k", "voice_id"?, "prepare"?, "pronunciations"?}
    -> audio in a saved voice.
POST /api/speak {"text", "code", "prepare_only": true, "pronunciations"?} -> {"lines": [...]} (no audio)

"prepare" (default true) runs script preparation first (api/_prep.py): Hindi/Hinglish to Devanagari,
numbers/times/money spelled out, pronunciation list applied. Send prepare=false with already prepared text.

Same pipeline as voice-compare/speak.py: Fish Drama 3, sentence chunks of <=250 chars, edge silence
trimmed, 0.25 s pause between chunks, loudness set to -18 LUFS, then encoded. ffmpeg comes from the
imageio-ffmpeg package, because Vercel's runtime has none installed.
"""
import hmac, json, os, re, subprocess, tempfile, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler
import sys
from pathlib import Path

import ssl

import certifi
import imageio_ffmpeg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _prep  # noqa: E402

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
MAX_CHARS = 1000   # typed text per request, to cap credit spend
MAX_PREPARED = 3000  # prepared text is longer (Devanagari, numbers in words)
MAX_CHUNK = 250    # same as speak.py --max-chars
GAP = 0.25         # same as speak.py --gap
LUFS = -18         # same as speak.py --lufs

FORMATS = {  # same as speak.py
    "mp3":    ("audio/mpeg", "mp3", ["-ar", "44100", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3"]),
    "pcm8k":  ("audio/wav", "wav", ["-ar", "8000", "-c:a", "pcm_s16le", "-f", "wav"]),
    "ulaw8k": ("audio/wav", "wav", ["-ar", "8000", "-c:a", "pcm_mulaw", "-f", "wav"]),
}


def split_sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?।])\s+", text) if s.strip()]


def chunk_text(text, max_chars=MAX_CHUNK):
    chunks, cur = [], ""
    for s in split_sentences(text.replace("\n", " ")):
        if cur and len(cur) + 1 + len(s) > max_chars:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def fish_tts(text, voice_id, retries=2):
    body = json.dumps({"text": text, "reference_id": voice_id, "format": "wav",
                       "sample_rate": 44100, "latency": "normal"}).encode()
    headers = {"Authorization": f"Bearer {os.environ['FISH_API_KEY']}", "Content-Type": "application/json",
               "model": os.environ.get("FISH_MODEL", "drama-3")}
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request("https://api.fish.audio/v1/tts", data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=120, context=SSL_CTX) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == retries:
                raise
        except Exception:
            if attempt == retries:
                raise
        time.sleep(2 * (attempt + 1))


def render(chunks_wav, fmt):
    """Trim edge silence on each chunk, join with GAP pauses, set loudness, encode (as speak.py)."""
    enc = FORMATS[fmt][2]
    trim = ("silenceremove=start_periods=1:start_threshold=-50dB,areverse,"
            "silenceremove=start_periods=1:start_threshold=-50dB,areverse")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        inputs, graph = [], ""
        for i, wav in enumerate(chunks_wav):
            (d / f"{i}.wav").write_bytes(wav)
            inputs += ["-i", str(d / f"{i}.wav")]
            pad = f",apad=pad_dur={GAP}" if i < len(chunks_wav) - 1 else ""
            graph += f"[{i}:a]aformat=sample_rates=44100:channel_layouts=mono,{trim}{pad}[c{i}];"
        graph += "".join(f"[c{i}]" for i in range(len(chunks_wav)))
        graph += (f"concat=n={len(chunks_wav)}:v=0:a=1,loudnorm=I={LUFS}:TP=-2:LRA=11,"
                  f"aresample=44100,asetpts=N/SR/TB[out]")
        out = d / "out.bin"
        subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph,
                        "-map", "[out]", "-ac", "1", *enc, str(out)], check=True)
        return out.read_bytes()


class handler(BaseHTTPRequestHandler):
    def _send(self, status, body, ctype="application/json", filename=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps({"error": body}).encode())

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send(400, "Bad request")
        code = os.environ.get("ACCESS_CODE", "")
        if not code or not hmac.compare_digest(str(data.get("code", "")), code):
            return self._send(401, "Wrong access code")
        if not os.environ.get("FISH_API_KEY") or not os.environ.get("FISH_VOICE_ID"):
            return self._send(500, "Server not configured yet (FISH_API_KEY missing)")
        text = str(data.get("text", "")).strip()
        fmt = data.get("format", "mp3")
        if fmt not in FORMATS:
            return self._send(400, "Unknown format")
        if not text:
            return self._send(400, "Type something first")
        should_prepare = data.get("prepare", True) is not False
        if len(text) > (MAX_CHARS if should_prepare else MAX_PREPARED):
            return self._send(400, f"Keep it under {MAX_CHARS} characters")
        if should_prepare or data.get("prepare_only"):
            if not os.environ.get("SARVAM_API_KEY"):
                return self._send(500, "Server not configured yet (SARVAM_API_KEY missing)")
            lines = _prep.prepare(text, data.get("pronunciations"))
            if data.get("prepare_only"):
                body = json.dumps({"lines": lines}, ensure_ascii=False).encode()
                return self._send(200, body, "application/json; charset=utf-8")
            text = " ".join(l["prepared"] for l in lines)
        try:
            voice_id = str(data.get("voice_id") or os.environ["FISH_VOICE_ID"])
            if not re.fullmatch(r"[0-9a-f]{32}", voice_id):
                return self._send(400, "Unknown voice")
            wavs = [fish_tts(c, voice_id) for c in chunk_text(text)]
        except urllib.error.HTTPError as e:
            return self._send(502, f"Voice service error ({e.code})")
        except Exception:
            return self._send(502, "Voice service unavailable, try again")
        try:
            audio = render(wavs, fmt)
        except Exception:
            return self._send(500, "Audio processing failed")
        ctype, ext, _ = FORMATS[fmt]
        self._send(200, audio, ctype, f"heet-voice.{ext}")
