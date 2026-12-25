"""Management panel: live balances plus locally counted usage. Keys are never sent to the browser."""
import asyncio, json, os, re
from fastapi.responses import FileResponse
import config

FILE = config.ROOT / "usage.json"
try:
    U = json.loads(FILE.read_text())
except (OSError, ValueError):
    U = {}

def add(name, **values):
    row = U.setdefault(name, {})
    for k, v in values.items():
        row[k] = row.get(k, 0) + (v or 0)

def admin_key(i, c):
    """CARTESIA_ADMIN_KEY_<NAME>, else secrets/cartesia_admin.txt (one key for all, or 3 in order)."""
    env = os.getenv(f"CARTESIA_ADMIN_KEY_{c.upper()}", "").strip()
    path = config.ROOT / "secrets" / "cartesia_admin.txt"
    found = re.findall(r"sk_car_admin_[\w-]+", path.read_text(encoding="utf-8-sig")) if path.exists() else []
    return env or (found[min(i, len(found) - 1)] if found else "")

def register(app, http, chars, or_keys, dg_key):
    async def record(resp):
        try:
            await resp.aread()
            req, url, ok = resp.request, str(resp.request.url), resp.is_success
            if url.endswith("/chat/completions"):
                i = or_keys.index(req.headers["authorization"][7:]) + 1
                use = resp.json().get("usage", {}) if ok else {}
                add(f"openrouter_{i}", requests=1, errors=not ok, tokens=use.get("total_tokens"), cost=use.get("cost"))
            elif url.endswith("/tts/bytes"):
                body = json.loads(req.content)
                c = next(n for n, v in chars.items() if v["voice"] == body["voice"]["id"])
                add(f"tts_{c}", requests=1, errors=not ok, chars=len(body["transcript"]) if ok else 0)
            elif "/v1/listen" in url:
                add("stt", requests=1, errors=not ok, seconds=resp.json()["metadata"]["duration"] if ok else 0)
            else:
                return
            FILE.write_text(json.dumps(U))
        except Exception:
            pass  # counting must never break a conversation
    http.event_hooks = {"response": [record]}

    async def get(url, headers):
        try:
            r = await http.get(url, headers=headers, timeout=10)
            return r.json() if r.is_success else {"error": f"HTTP {r.status_code}"}
        except Exception as e:
            return {"error": type(e).__name__}

    async def openrouter(i, key):
        h = {"Authorization": f"Bearer {key}"}
        info, acct = await asyncio.gather(get("https://openrouter.ai/api/v1/key", h),
                                          get("https://openrouter.ai/api/v1/credits", h))
        d, a = info.get("data", {}), acct.get("data", {})
        left = d.get("limit_remaining")
        if a.get("total_credits") is not None:
            balance = a["total_credits"] - a["total_usage"]
            left = balance if left is None else min(left, balance)
        local = U.get(f"openrouter_{i}", {})
        good = local.get("requests", 0) - local.get("errors", 0)
        avg = local.get("cost", 0) / good if good else 0
        return {"name": f"OpenRouter key {i}", "left": left, "unit": "USD", "used": d.get("usage"),
                "today": d.get("usage_daily"), "turns": int(max(left, 0) / avg) if left is not None and avg else None,
                "local": local, "note": info.get("error") or ("" if left is not None else "Balance nahi mila: key par limit set karein.")}

    async def cartesia(i, c):
        local, key, left, note = U.get(f"tts_{c}", {}), admin_key(i, c), None, ""
        if key:
            data = await get("https://api.cartesia.ai/balance",
                             {"Authorization": f"Bearer {key}", "Cartesia-Version": "2026-08-14"})
            left, note = data.get("remaining_credits"), data.get("error", "")
        elif os.getenv(f"CARTESIA_CREDITS_{c.upper()}"):
            left = float(os.environ[f"CARTESIA_CREDITS_{c.upper()}"]) - local.get("chars", 0)
            note = "Anumaan: aapke diye credits minus panel ke gine characters."
        else:
            note = "Balance ke liye Cartesia admin key chahiye."
        good = local.get("requests", 0) - local.get("errors", 0)
        avg = local.get("chars", 0) / good if good else 200
        return {"name": f"Cartesia TTS: {c}", "left": left, "unit": "credits",
                "turns": int(max(left, 0) / avg) if left is not None else None, "local": local, "note": note}

    async def deepgram():
        h, local, left = {"Authorization": f"Token {dg_key}"}, U.get("stt", {}), None
        projects = await get("https://api.deepgram.com/v1/projects", h)
        note = projects.get("error", "")
        if projects.get("projects"):
            data = await get(f"https://api.deepgram.com/v1/projects/{projects['projects'][0]['project_id']}/balances", h)
            note = data.get("error", "")
            usd = [b["amount"] for b in data.get("balances", []) if b.get("units") == "usd"]
            left = sum(usd) if usd else None
        good = local.get("requests", 0) - local.get("errors", 0)
        seconds = local.get("seconds", 0) / good if good else 6
        price = float(os.getenv("DEEPGRAM_PRICE_PER_MIN") or 0.0077)
        return {"name": "Deepgram STT", "left": left, "unit": "USD", "local": local,
                "turns": int(max(left, 0) / (seconds / 60 * price)) if left is not None else None,
                "note": "Balance dekhne ki permission is key me nahi (ya request fail hui)." if note else ""}

    @app.get("/management.html")
    def panel():
        return FileResponse(config.ROOT / "management.html")

    @app.get("/api/admin/status")
    async def status():
        routers = await asyncio.gather(*(openrouter(i + 1, k) for i, k in enumerate(or_keys)))
        voices = await asyncio.gather(*(cartesia(i, c) for i, c in enumerate(chars)))
        stt = await deepgram()
        llm = None if any(r["turns"] is None for r in routers) else sum(r["turns"] for r in routers)
        capacity = {}
        for c, v in zip(chars, voices):
            known = [x for x in (llm, v["turns"], stt["turns"]) if x is not None]
            capacity[c] = {"turns": min(known) if known else None, "partial": len(known) < 3}
        return {"capacity": capacity, "services": [*routers, *voices, stt]}
