import asyncio, base64, io, logging, os, re, threading, uuid, wave
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

import config

log = logging.getLogger("uvicorn.error")
CHARS, OR_KEYS, DEEPGRAM_KEY = config.load()
FRONTEND = config.ROOT / "frontend"
MODEL = os.getenv("OPENROUTER_MODEL") or "google/gemini-3.8-flash"
TTS_MODEL = os.getenv("CARTESIA_TTS_MODEL") or "sonic-3.6"
STT_MODEL = os.getenv("DEEPGRAM_MODEL") or "nova"  # nova supports hi-Latn (Hinglish)
SPOKEN = {"azad": "ur", "bhagat": "hi", "gandhi": "hi"}
REPLY_IN = {"ur": "simple Urdu, written in Urdu script", "hi": "simple Hindi, written in Devanagari script"}

# Personas are read from the pages' own systemInstruction, so they stay exactly as written.
STYLE = ("\n\nOVERRIDING STYLE RULE: Keep every response short and concise, 1-5 lines, in simple natural language. "
         "No unnecessary details, introductions or repetition. If asked for more, give another short response "
         "in character. Your text is spoken aloud: no markdown, lists or emojis.")
PERSONAS = {}
for c in CHARS:
    m = re.search(r"systemInstruction:.*?text:\s*`(.*?)`", (FRONTEND / f"{c}.html").read_text(encoding="utf-8"), re.S)
    if not m:
        raise SystemExit(f"No systemInstruction found in frontend/{c}.html")
    PERSONAS[c] = m.group(1).replace('\\"', '"') + STYLE + (
        "\n\nLANGUAGE OVERRIDE: The student's speech reaches you as transcribed text, usually romanized Hinglish. "
        f"Reply in {REPLY_IN[SPOKEN[c]]}, unless the student asks for another language.")

class RoundRobin:
    def __init__(self, keys):
        self.keys, self.count, self.lock = keys, 0, threading.Lock()
    def order(self):
        """Key indexes for one request: the scheduled key first, the other only as fallback."""
        with self.lock:
            first = self.count % len(self.keys)
            self.count += 1
        return [first, 1 - first]

rotator = RoundRobin(OR_KEYS)
http = httpx.AsyncClient(timeout=30)
sessions: OrderedDict = OrderedDict()  # (character, session) -> {"lock", "history"}

async def llm(messages):
    for i in rotator.order():
        try:
            r = await http.post("https://openrouter.ai/api/v1/chat/completions",
                                headers={"Authorization": f"Bearer {OR_KEYS[i]}"},
                                json={"model": MODEL, "messages": messages, "max_tokens": 1500,
                                      "reasoning": {"effort": "low"}})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"].strip()
            if text:
                log.info("OpenRouter key %d answered", i + 1)
                return text
            log.warning("OpenRouter key %d returned empty text", i + 1)
        except (httpx.HTTPError, KeyError, IndexError, ValueError, AttributeError) as e:
            log.warning("OpenRouter key %d failed: %s", i + 1, e)
    raise RuntimeError("Both OpenRouter keys failed")

async def chat(character, session, message):
    s = sessions.setdefault((character, session), {"lock": asyncio.Lock(), "history": []})
    sessions.move_to_end((character, session))
    while len(sessions) > 200:
        sessions.popitem(last=False)
    async with s["lock"]:
        user = {"role": "user", "content": message}
        reply = await llm([{"role": "system", "content": PERSONAS[character]}, *s["history"], user])
        s["history"] = (s["history"] + [user, {"role": "assistant", "content": reply}])[-20:]
    return reply

async def cartesia(character, path, **kwargs):
    r = await http.post(f"https://api.cartesia.ai{path}",
                        headers={"X-API-Key": CHARS[character]["key"], "Cartesia-Version": "2026-03-01"}, **kwargs)
    if r.is_error:
        log.error("Cartesia %s (%s) %s: %s", path, character, r.status_code, r.text[:300])
        r.raise_for_status()
    return r

async def tts(character, text):
    """Raw PCM16 mono 24 kHz, the format the pages already play."""
    lang = "ur" if re.search(r"[\u0600-\u06ff]", text) else "hi" if re.search(r"[\u0900-\u097f]", text) else "en"
    r = await cartesia(character, "/tts/bytes", json={
        "model_id": TTS_MODEL, "transcript": text, "language": lang,
        "voice": {"mode": "id", "id": CHARS[character]["voice"]},
        "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000}})
    return r.content

def wav(pcm, rate):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
    return out.getvalue()

async def stt(character, pcm):
    """Deepgram: Hinglish (Latin script) first; native script via nova-3 only if that request fails."""
    for model, language in ((STT_MODEL, "hi-Latn"), ("nova-3", SPOKEN[character])):
        r = await http.post("https://api.deepgram.com/v1/listen",
                            params={"model": model, "language": language, "punctuate": "true"},
                            headers={"Authorization": f"Token {DEEPGRAM_KEY}", "Content-Type": "audio/wav"},
                            content=wav(pcm, 16000))
        if r.is_success:
            text = r.json()["results"]["channels"][0]["alternatives"][0]["transcript"].strip()
            log.info("STT %s/%s heard: %s", model, language, text)
            return text
        log.warning("Deepgram %s/%s failed %s: %s", model, language, r.status_code, r.text[:300])
    r.raise_for_status()

def find_video(name):
    """Also finds Windows-style name.mp4.mp4, different letter case, or a file left next to app.py."""
    wanted = (name.lower(), name.lower() + ".mp4")
    for folder in (FRONTEND, config.ROOT):
        if folder.is_dir():
            files = {f.name.lower(): f for f in folder.iterdir() if f.is_file()}
            for w in wanted:
                if w in files:
                    return files[w]

def video_status(name):
    path = find_video(name)
    if not path:
        return "MISSING"
    with path.open("rb") as f:
        return "ok" if f.read(12)[4:8] == b"ftyp" else "NOT A VALID MP4 (copy it again)"

VIDEOS = [f"{p}{kind}.mp4" for p in ("", "bhagat_", "gandhi_") for kind in ("idle", "talk")]
for v in VIDEOS:
    log.info("Video %s: %s (%s)", v, video_status(v), find_video(v))

app = FastAPI(title="History Exhibition AI")

class ChatIn(BaseModel):
    character: str
    message: str = Field(min_length=1, max_length=2000)
    session_id: str = Field("default", max_length=64)

class TtsIn(BaseModel):
    character: str
    text: str = Field(min_length=1, max_length=2000)

def test_api():
    """Set DISABLE_TEST_API=1 on a public host: the pages do not use /api/chat or /api/tts."""
    if os.getenv("DISABLE_TEST_API") == "1":
        raise HTTPException(404)

def check(character):
    if character not in CHARS:
        raise HTTPException(404, "character must be azad, bhagat or gandhi")

@app.get("/api/health")
def health():
    return {"status": "ok", "videos": {v: video_status(v) for v in VIDEOS}, "characters": list(CHARS), "openrouter_keys": len(OR_KEYS), "model": MODEL}

@app.post("/api/chat", dependencies=[Depends(test_api)])
async def api_chat(body: ChatIn):
    check(body.character)
    try:
        return {"reply": await chat(body.character, body.session_id, body.message)}
    except RuntimeError as e:
        raise HTTPException(502, str(e))

@app.post("/api/tts", dependencies=[Depends(test_api)])
async def api_tts(body: TtsIn):
    check(body.character)
    try:
        return Response(wav(await tts(body.character, body.text), 24000), media_type="audio/wav")
    except httpx.HTTPError:
        raise HTTPException(502, "Cartesia request failed; see server log")

@app.websocket("/ws/{character}")
async def voice(ws: WebSocket, character: str, session: str = "default"):
    origin = ws.headers.get("origin")
    if character not in CHARS or (origin and urlparse(origin).netloc != ws.headers.get("host")):
        return await ws.close(code=1008)
    await ws.accept()
    audio = bytearray()
    try:
        while True:
            msg = await ws.receive_json()
            for chunk in msg.get("realtimeInput", {}).get("mediaChunks", []):
                if len(audio) < 16000 * 2 * 60:  # 60 s cap
                    audio += base64.b64decode(chunk["data"])
            if not msg.get("clientContent", {}).get("turnComplete"):
                continue
            pcm, audio = bytes(audio), bytearray()
            heard = await stt(character, pcm) if pcm else ""
            if not heard:
                return await ws.close(code=4000)  # page shows "Tap Mic to Retry"
            speech = await tts(character, await chat(character, session[:64], heard))
            # One chunk keeps the talk video running without flicker.
            await ws.send_json({"serverContent": {"modelTurn": {"parts": [
                {"inlineData": {"data": base64.b64encode(speech).decode()}}]}}})
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("Voice turn failed (%s)", character)
        await ws.close(code=1011)

import admin
admin.register(app, http, CHARS, OR_KEYS, DEEPGRAM_KEY)

@app.get("/")
def home():
    return FileResponse(config.ROOT / "index.html")

# Only these root files are public, so secrets and code are never served.
ROOT_FILES = ("index.html", "select.html", "index.png", "select.png")

@app.get("/{name}")
def root_file(name: str):
    if name not in ROOT_FILES:
        raise HTTPException(404)
    return FileResponse(config.ROOT / name)

# Open a fighter page with ?debug=1 to see taps, errors, socket and mic status on screen.
DEBUG_JS = """<script>
if (location.search.includes('debug')) {
  const lines = [];
  const show = t => {
    lines.push(t);
    let b = document.getElementById('dbg');
    if (!b && document.body) {
      b = document.body.appendChild(document.createElement('pre'));
      b.id = 'dbg';
      b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:9999;margin:0;padding:8px;background:#000c;color:#0f0;font:12px monospace;white-space:pre-wrap;pointer-events:none';
    }
    if (b) b.textContent = lines.slice(-12).join(String.fromCharCode(10));
  };
  addEventListener('DOMContentLoaded', () => show('page ready, secure=' + isSecureContext));
  addEventListener('error', e => show('JS ERROR: ' + e.message + ' line ' + e.lineno));
  addEventListener('unhandledrejection', e => show('PROMISE: ' + e.reason));
  addEventListener('click', e => show('tap: ' + (e.target.id || e.target.getAttribute('class') || e.target.tagName)), true);
  const Socket = WebSocket;
  window.WebSocket = class extends Socket {
    constructor(u) {
      super(u);
      show('WS connecting ' + u.split('?')[0]);
      this.addEventListener('open', () => show('WS open'));
      this.addEventListener('close', e => show('WS closed ' + e.code));
    }
  };
  const media = navigator.mediaDevices;
  if (!media) show('mic API missing');
  else {
    const ask = media.getUserMedia.bind(media);
    media.getUserMedia = c => { show('asking mic'); return ask(c).then(
      s => { show('mic allowed'); return s; },
      e => { show('mic error: ' + e.name); throw e; }); };
  }
}
</script>"""

@app.get("/frontend/{name}")
def frontend(name: str):
    if name != Path(name).name or "\\" in name:
        raise HTTPException(404)
    if name.endswith(".mp4"):
        video = find_video(name)
        if not video:
            raise HTTPException(404, f"{name} not found in {FRONTEND}")
        return FileResponse(video, media_type="video/mp4")
    path = FRONTEND / name
    if path.suffix != ".html" or not path.is_file():
        raise HTTPException(404, f"{name} not found in {FRONTEND}")
    # Served copy only: point the page's socket at this server. The file on disk is not changed.
    uri = ("const URI = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}"
           f"/ws/{path.stem}?session={uuid.uuid4().hex}`;")
    html, n = re.subn(r"const URI = `[^\n]*`;", lambda _: uri, path.read_text(encoding="utf-8"))
    if n != 1:
        raise HTTPException(500, "URI line not found in page")
    # If Start fails, show the real browser error above the page's own message.
    html = re.sub(r'\.catch\(\(\) => \{(\s*)alert\(', lambda m: (
        '.catch((e) => {' + m.group(1) + 'alert(e.name + ": " + e.message + " | video error code: " + '
        '(idleVideo.error?.code || talkVideo.error?.code || "none") + "\\n" + '), html)
    # The page's mic button sets a cooldown and then startMicStream() refused to run because of it.
    html = html.replace("if (isRecording || isMicOnCooldown) return;", "if (isRecording) return;")
    html = html.replace("<head>", "<head>" + DEBUG_JS, 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})
