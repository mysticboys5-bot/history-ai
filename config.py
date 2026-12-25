import os, re
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
CHARACTERS = ("azad", "bhagat", "gandhi")

def _read(name):
    p = ROOT / "secrets" / name
    return p.read_text(encoding="utf-8-sig") if p.exists() else ""

def load():
    tts = re.findall(r"sk_car_[\w-]+", _read("voice_api_.txt"))      # order: Azad, Bhagat, Gandhi
    router = re.findall(r"sk-or-[\w-]+", _read("openrouter_apis.txt"))
    voices, label = {}, ""
    for line in _read("Voice_ID_s.txt").splitlines():                 # matched by label
        found = re.search(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", line)
        label = next((c for c in CHARACTERS if c in line.lower()), label)
        if found and label:
            voices[label] = found.group()
    missing = []
    def pick(env, fallback, hint):
        value = os.getenv(env, "").strip() or fallback
        if not value:
            missing.append(f"  - {env} (or {hint})")
        return value
    chars = {c: {
        "key": pick(f"CARTESIA_API_KEY_{c.upper()}", tts[i] if i < len(tts) else "", f"key #{i+1} in secrets/voice_api_.txt"),
        "voice": pick(f"CARTESIA_VOICE_ID_{c.upper()}", voices.get(c, ""), f"'{c}' label + ID in secrets/Voice_ID_s.txt"),
    } for i, c in enumerate(CHARACTERS)}
    keys = [pick(f"OPENROUTER_API_KEY_{i+1}", router[i] if i < len(router) else "", f"key #{i+1} in secrets/openrouter_apis.txt") for i in range(2)]
    found = re.search(r"\b[0-9a-fA-F]{32,}\b", _read("stt_api.txt"))
    deepgram = pick("DEEPGRAM_API_KEY", found.group() if found else "", "key in secrets/stt_api.txt")
    if missing:
        raise SystemExit("Missing configuration:\n" + "\n".join(missing))
    return chars, keys, deepgram
