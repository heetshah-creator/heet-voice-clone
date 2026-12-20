"""Voice onboarding API (Vercel Python function). All actions need the access code.

  POST /api/onboard?action=check     raw audio body (X-Filename header) -> checks; if none fail:
                                     cleaned reference (mp3, base64) + draft transcript
  POST /api/onboard?action=preview   {"reference": b64 mp3, "transcript"} -> 5 test lines (mp3, base64)
                                     Instant clone: nothing is saved in Fish yet.
  POST /api/onboard?action=approve   {"name", "reference", "transcript"} -> saves a Fish voice, returns its id
  GET  /api/onboard?action=voices    -> voices made here (Fish models tagged "voice-studio") + the default voice

Checks and cleanup are the same as studio/audio.py (local version). Generation uses the
Fish API with Drama 3; self-hosted Drama 3 matched it in testing.
"""
import base64, concurrent.futures as cf, hmac, json, os, re, ssl, subprocess, tempfile, uuid, wave
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import certifi
import imageio_ffmpeg
import msgpack
import numpy as np

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
SSL = ssl.create_default_context(cafile=certifi.where())
SR = 44100
MAX_UPLOAD = 4_000_000  # Vercel caps request bodies at 4.5 MB
TAG = "voice-studio"
MODEL = os.environ.get("FISH_MODEL", "drama-3")

PREVIEW_LINES = [
    {"id": "1_short", "label": "Short line", "text": "Okay, thank you so much."},
    {"id": "2_long", "label": "Long sentence",
     "text": "I wanted to take a minute to tell you about something we've been working on, because I "
             "really think it will make a difference for everyone who uses it every day."},
    {"id": "3_hindi", "label": "Hindi",
     "text": "नमस्ते, आज का दिन बहुत अच्छा रहा, और मुझे पूरा भरोसा है कि कल का काम भी समय पर पूरा हो जाएगा।"},
    {"id": "4_hinglish", "label": "Hinglish",
     "text": "सुनो, कल मैंने ये नया फ़ीचर ट्राई किया, और सच में ये उम्मीद से कहीं ज़्यादा अच्छा चला।"},
    {"id": "5_numbers", "label": "Numbers and a name",
     "text": "Your order number is four five two eight, and it will reach Lucknow by the twenty-first of March."},
]


# ---------------------------------------------------------------- audio (as studio/audio.py)

def ff(*args):
    return subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-y", *args], capture_output=True, text=True, check=True)


def wav_seconds(path):
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def load16k(path):
    raw = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True, stdin=subprocess.DEVNULL).stdout
    return np.frombuffer(raw, np.float32)


def measure(path):
    x, hop = load16k(path), 800
    n = len(x) // hop
    if n < 10:
        return {"seconds": len(x) / 16000, "speech_seconds": 0, "speech_db": -100, "noise_db": -100, "snr_db": 0,
                "clipped_pct": 0}
    db = 20 * np.log10(np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1)) + 1e-9)
    noise, speech = float(np.percentile(db, 10)), float(np.percentile(db, 90))
    thresh = max(noise + 0.4 * (speech - noise), -50)
    return {"seconds": round(len(x) / 16000, 1), "speech_seconds": round(float((db > thresh).sum() * hop / 16000), 1),
            "speech_db": round(speech, 1), "noise_db": round(noise, 1), "snr_db": round(speech - noise, 1),
            "clipped_pct": round(float((np.abs(x) >= 0.99).mean() * 100), 3)}


def checks(m):
    out = []
    add = lambda name, status, value, tip="": out.append({"check": name, "status": status, "value": value, "tip": tip})
    s = m["speech_seconds"]
    add("Amount of speech", "fail" if s < 10 else "warn" if s < 20 else "pass", f"{s:.0f} s of speech",
        "Record at least 30–60 seconds, talking continuously." if s < 20 else "")
    v = m["speech_db"]
    add("Volume", "fail" if v < -45 else "warn" if v < -35 else "pass", f"{v:.0f} dB",
        "Too quiet: hold the phone about 15 cm from your mouth and speak at normal volume." if v < -35 else "")
    n = m["snr_db"]
    add("Background noise", "fail" if n < 15 else "warn" if n < 25 else "pass", f"{n:.0f} dB above background",
        "Too noisy: record in a small quiet room (soft furnishings help), away from fans and AC." if n < 25 else "")
    c = m["clipped_pct"]
    add("Distortion", "fail" if c > 0.1 else "warn" if c > 0.01 else "pass", f"{c:.3f}% clipped",
        "Too loud / distorted: move the phone a little further away." if c > 0.01 else "")
    return out


def pauses(path, noise_db, min_len):
    log = ff("-i", str(path), "-af", f"silencedetect=noise={noise_db:.1f}dB:d={min_len}", "-f", "null", "-").stderr
    s = [float(v) for v in re.findall(r"silence_start: ([\d.]+)", log)]
    e = [float(v) for v in re.findall(r"silence_end: ([\d.]+)", log)]
    return list(zip(s, e))


def pause_threshold(m):
    return max(m["speech_db"] - 6, m["noise_db"] + 6)


def clean(src_wav, dst_wav, m, max_len=30.0, max_pause=0.25, lufs=-23):
    dur, ps = wav_seconds(src_wav), pauses(src_wav, pause_threshold(m), max_pause)
    keep, cur, half = [], 0.0, max_pause / 2
    for s, e in ps:
        if s <= 0.05:
            cur = e - 0.05
            continue
        if e >= dur - 0.05:
            keep.append((cur, s + 0.1))
            cur = None
            break
        keep.append((cur, s + half))
        cur = e - half
    if cur is not None:
        keep.append((cur, dur))
    keep = [(max(0.0, s), e) for s, e in keep if e - s > 0.02]
    graph = ("".join(f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[p{i}];" for i, (s, e) in enumerate(keep))
             + "".join(f"[p{i}]" for i in range(len(keep))) + f"concat=n={len(keep)}:v=0:a=1,"
             f"highpass=f=80,afftdn=nr=12:nf=-50:tn=1,loudnorm=I={lufs}:TP=-3:LRA=11,"
             f"atrim=0:{max_len},asetpts=PTS-STARTPTS,afade=t=out:st={max(0, max_len - 0.1)}:d=0.1[out]")
    ff("-i", str(src_wav), "-filter_complex", graph, "-map", "[out]", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le",
       str(dst_wav))
    return {"pauses_shortened": len(ps), "gap_seconds_removed": round(sum(max(0, e - s - max_pause) for s, e in ps), 1),
            "seconds": round(wav_seconds(dst_wav), 1)}


def stt_chunks(wav, m, max_chunk=25.0):
    dur = wav_seconds(wav)
    gaps = [(s + e) / 2 for s, e in pauses(wav, pause_threshold(m), 0.1)]
    cuts, last = [], 0.0
    while dur - last > max_chunk:
        opts = [g for g in gaps if last + 5 < g <= last + max_chunk]
        last = max(opts) if opts else last + max_chunk
        cuts.append(last)
    b = [0.0, *cuts, dur]
    return list(zip(b[:-1], b[1:]))


# ---------------------------------------------------------------- external services

def http(url, data=None, headers=None, method=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
        return r.read()


def multipart(fields, files):
    """fields: {name: str}; files: {name: (filename, bytes, mime)} -> (body, content_type)"""
    b = uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, (fn, data, mime) in files.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
        out += data + b"\r\n"
    return out + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def transcribe(wav, m, tmp):
    parts = []
    for i, (s, e) in enumerate(stt_chunks(wav, m)):
        chunk = Path(tmp) / f"stt{i}.wav"
        ff("-ss", f"{s:.3f}", "-to", f"{e:.3f}", "-i", str(wav), "-ac", "1", "-ar", "16000", str(chunk))
        body, ctype = multipart({"model": "saaras:v3", "mode": "codemix", "language_code": "unknown"},
                                {"file": (chunk.name, chunk.read_bytes(), "audio/wav")})
        res = json.loads(http("https://api.sarvam.ai/speech-to-text", body,
                              {"api-subscription-key": os.environ["SARVAM_API_KEY"], "Content-Type": ctype}))
        parts.append(res.get("transcript", "").strip())
    return " ".join(p for p in parts if p)


def fish_tts_inline(text, ref_audio, ref_text):
    body = msgpack.packb({"text": text, "format": "mp3", "mp3_bitrate": 128, "latency": "normal",
                          "references": [{"audio": ref_audio, "text": ref_text}]}, use_bin_type=True)
    return http("https://api.fish.audio/v1/tts", body, {
        "Authorization": f"Bearer {os.environ['FISH_API_KEY']}", "Content-Type": "application/msgpack", "model": MODEL})


def fish_create_voice(name, ref_audio, ref_text):
    fields = {"type": "tts", "title": name[:100], "visibility": "private", "train_mode": "fast",
              "enhance_audio_quality": "false", "tags": TAG, "texts": ref_text,
              "description": "Created in the voice onboarding page"}
    body, ctype = multipart(fields, {"voices": ("reference.mp3", ref_audio, "audio/mpeg")})
    res = json.loads(http("https://api.fish.audio/model", body,
                          {"Authorization": f"Bearer {os.environ['FISH_API_KEY']}", "Content-Type": ctype}))
    return res["_id"]


def fish_list_voices():
    q = urllib.parse.urlencode({"self": "true", "tag": TAG, "page_size": 100, "sort_by": "created_at"})
    res = json.loads(http(f"https://api.fish.audio/model?{q}", headers={"Authorization": f"Bearer {os.environ['FISH_API_KEY']}"}))
    voices = [{"id": v["_id"], "name": v.get("title", "?"), "created_at": v.get("created_at")} for v in res.get("items", [])]
    default = os.environ.get("FISH_VOICE_ID")
    if default and all(v["id"] != default for v in voices):
        voices.append({"id": default, "name": "Heet (original)", "created_at": None})
    return voices


# ---------------------------------------------------------------- handler

class handler(BaseHTTPRequestHandler):
    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self):
        code = os.environ.get("ACCESS_CODE", "")
        given = self.headers.get("X-Access-Code", "")
        return bool(code) and hmac.compare_digest(given, code)

    def _action(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("action", [""])[0]

    def do_GET(self):
        if not self._authorised():
            return self._send(401, {"error": "Wrong access code"})
        if self._action() != "voices":
            return self._send(400, {"error": "Unknown action"})
        try:
            return self._send(200, {"voices": fish_list_voices()})
        except Exception:
            return self._send(502, {"error": "Couldn't load voices from Fish"})

    def do_POST(self):
        if not self._authorised():
            return self._send(401, {"error": "Wrong access code"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            return self._send(413, {"error": "File too big (max 4 MB). Trim it, or export just the audio."})
        body = self.rfile.read(length)
        action = self._action()
        try:
            if action == "check":
                return self._send(200, self.check(body))
            data = json.loads(body or b"{}")
            ref = base64.b64decode(data.get("reference", ""))
            text = str(data.get("transcript", "")).strip()
            if not ref or not text:
                return self._send(400, {"error": "Missing reference audio or transcript"})
            if action == "preview":
                return self._send(200, {"lines": self.preview(ref, text)})
            if action == "approve":
                name = str(data.get("name", "")).strip()
                if not name:
                    return self._send(400, {"error": "Give the voice a name"})
                return self._send(200, {"voice_id": fish_create_voice(name, ref, text), "name": name})
            return self._send(400, {"error": "Unknown action"})
        except urllib.error.HTTPError as e:
            return self._send(502, {"error": f"Voice service error ({e.code})"})
        except subprocess.CalledProcessError:
            return self._send(400, {"error": "Couldn't read that file. Upload an audio or video file."})
        except Exception as e:
            return self._send(500, {"error": f"Something went wrong: {type(e).__name__}"})

    def check(self, audio: bytes):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(self.headers.get("X-Filename", "audio.webm")).suffix.lower() or ".webm"
            src = Path(tmp) / f"original{re.sub(r'[^a-z0-9.]', '', ext)}"
            src.write_bytes(audio)
            raw = Path(tmp) / "raw.wav"
            ff("-i", str(src), "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(raw))
            m = measure(raw)
            result = {"measure": m, "checks": checks(m)}
            if any(c["status"] == "fail" for c in result["checks"]):
                return result
            ref_wav = Path(tmp) / "reference.wav"
            result["cleanup"] = clean(raw, ref_wav, m)
            ref_mp3 = Path(tmp) / "reference.mp3"
            ff("-i", str(ref_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(ref_mp3))
            result["reference"] = base64.b64encode(ref_mp3.read_bytes()).decode()
            try:
                result["transcript"] = transcribe(ref_wav, measure(ref_wav), tmp)
            except Exception:
                result["transcript"] = ""
                result["transcript_error"] = "Automatic transcript failed; type what is said in the clip."
            return result

    def preview(self, ref: bytes, text: str):
        def one(line):
            try:
                return line | {"audio": base64.b64encode(fish_tts_inline(line["text"], ref, text)).decode()}
            except Exception as e:
                return line | {"error": str(e)[:150]}
        with cf.ThreadPoolExecutor(5) as ex:
            return list(ex.map(one, PREVIEW_LINES))
