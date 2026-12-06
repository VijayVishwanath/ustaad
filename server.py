"""Ustaad voice gateway: browser <-> Gemini Live API bridge with grounded tools.

Run:   .venv\\Scripts\\python server.py      then open http://localhost:8000
Pages: /        technician app (push-to-talk, latency timer, evidence, confirm)
       /cmms    system-of-record screen (work orders and stock, auto-refreshing)
       /noise   synthetic factory noise generator
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

import mimetypes

# Windows can map .js to text/plain in the registry, which makes browsers refuse audio worklet modules.
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)
PACK = json.loads((ROOT / "data" / "pack.json").read_text(encoding="utf-8"))
load_dotenv(ROOT / ".env", override=True)

LANG_CODES = {"ta": ["ta-IN", "en-IN"], "te": ["te-IN", "en-IN"], "hi": ["hi-IN", "en-IN"], "en": ["en-IN"]}
LANG_NAMES = {
    "ta": "Tamil mixed with English (Tanglish)",
    "te": "Telugu mixed with English",
    "hi": "Hindi mixed with English (Hinglish)",
    "en": "Indian English",
}
VOCAB = ["Ustaad", "Press-4", "Press-6", "E-204", "E-311", "SK-250-H", "STR-12", "HF-46", "PS-88", "RV-1", "PG-1",
         "PG-2", "V-7", "Q1", "JB-3", "WO000087", "seal kit", "suction strainer", "relief valve", "lockout",
         "work order", "confirm"]

CONFIRM_RE = re.compile(
    r"(confirm|conform|kanfarm|\byes\b|\bok(ay)?\b|\bsari\b|\bseri\b|\baam+a+\b|\bavunu\b|\bhaan?\b"
    r"|கன்ஃபார்ம்|கன்பார்ம்|கன்பர்ம்|கன்ஃபர்ம்|சரி|ஆமா|ஆம்|కన్ఫర్మ్|కన్ఫామ్|కన్ఫార్మ్|సరే|అవును|कन्फर्म|कंफर्म|हाँ|हां|ठीक)",
    re.I,
)
CANCEL_RE = re.compile(r"(cancel|\bno\b|venda+m?|வேண்டாம்|vaddu|వద్దు|\bnahi+\b|नहीं|रद्द)", re.I)


# ----------------------------------------------------------------------------
# System of record. Tonight this is a local stand-in, labelled as such on screen.
# ----------------------------------------------------------------------------
class LocalRecords:
    label = "Local system of record (stand-in for the plant CMMS)"

    def __init__(self, path: Path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS parts(
              part_number TEXT PRIMARY KEY, name TEXT, quantity INTEGER, min_quantity INTEGER, location TEXT);
            CREATE TABLE IF NOT EXISTS work_orders(
              id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT UNIQUE, asset_id TEXT, title TEXT,
              description TEXT, priority TEXT, status TEXT, part_number TEXT, part_qty INTEGER,
              notes TEXT DEFAULT '', idem_key TEXT UNIQUE, created_by TEXT, created_at TEXT);
            """
        )
        if not self.db.execute("SELECT 1 FROM parts LIMIT 1").fetchone():
            self.reset()

    def reset(self) -> None:
        with self.lock:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM parts")
            self.db.execute("DELETE FROM work_orders")
            try:
                self.db.execute("DELETE FROM sqlite_sequence WHERE name='work_orders'")
            except sqlite3.Error:
                pass
            for p in PACK["parts"]:
                self.db.execute(
                    "INSERT INTO parts VALUES (?,?,?,?,?)",
                    (p["part_number"], p["name"], p["quantity"], p["min_quantity"], p["location"]),
                )
            # Historic work order from the knowledge pack, so new numbers continue from WO000088.
            self.db.execute(
                "INSERT INTO work_orders(id, number, asset_id, title, description, priority, status, part_number,"
                " part_qty, notes, idem_key, created_by, created_at) VALUES (87,'WO000087','PRESS-4',"
                "'E-204 main hydraulic pressure low','Oil weeping at the gland. Replaced seal kit SK-250-H.',"
                "'HIGH','COMPLETE','SK-250-H',1,"
                "'Bleed the air after fitting the kit, otherwise E-204 comes back within a shift.',"
                "'seed-87','seed data','2026-08-14 10:20')"
            )
            self.db.execute("COMMIT")

    @staticmethod
    def _norm(s: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", s.upper())

    def find_part(self, query: str) -> dict | None:
        q = self._norm(query or "")
        rows = [dict(r) for r in self.db.execute("SELECT * FROM parts").fetchall()]
        if not q:
            return None
        for r in rows:
            if self._norm(r["part_number"]) == q:
                return r
        for r in rows:
            if q in self._norm(r["part_number"]) or self._norm(r["part_number"]) in q:
                return r
        words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(w) > 2]
        best, score = None, 0
        for r in rows:
            name = r["name"].lower()
            s = sum(1 for w in words if w in name)
            if s > score:
                best, score = r, s
        return best

    def get_work_order(self, number: str) -> dict | None:
        r = self.db.execute("SELECT * FROM work_orders WHERE number=?", (number.upper().replace(" ", ""),)).fetchone()
        return dict(r) if r else None

    def commit_work_order(self, *, idem_key: str, asset_id: str, title: str, description: str, priority: str,
                          part_number: str | None, quantity: int, created_by: str) -> dict:
        """Create the work order and issue the part in one transaction. Idempotent on idem_key."""
        with self.lock:
            row = self.db.execute("SELECT * FROM work_orders WHERE idem_key=?", (idem_key,)).fetchone()
            if row:
                return {**dict(row), "duplicate_request": True}
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if part_number:
                    p = self.db.execute("SELECT * FROM parts WHERE part_number=?", (part_number,)).fetchone()
                    if not p:
                        raise ValueError(f"Unknown part {part_number}")
                    if p["quantity"] < quantity:
                        raise ValueError(
                            f"Not enough stock of {part_number}: {p['quantity']} available, {quantity} requested")
                    self.db.execute("UPDATE parts SET quantity = quantity - ? WHERE part_number=?",
                                    (quantity, part_number))
                cur = self.db.execute(
                    "INSERT INTO work_orders(asset_id, title, description, priority, status, part_number, part_qty,"
                    " idem_key, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (asset_id, title, description, priority, "OPEN", part_number, quantity if part_number else 0,
                     idem_key, created_by, time.strftime("%Y-%m-%d %H:%M:%S")),
                )
                number = f"WO{cur.lastrowid:06d}"
                self.db.execute("UPDATE work_orders SET number=? WHERE id=?", (number, cur.lastrowid))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return self.get_work_order(number)  # read-after-write

    def add_note(self, number: str, note: str) -> dict | None:
        wo = self.get_work_order(number)
        if not wo:
            return None
        with self.lock:
            merged = (wo["notes"] + " " if wo["notes"] else "") + note.strip()
            self.db.execute("UPDATE work_orders SET notes=? WHERE number=?", (merged, wo["number"]))
        return self.get_work_order(wo["number"])

    def work_orders_for(self, asset_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM work_orders WHERE asset_id=? ORDER BY id", (asset_id,)).fetchall()]

    def state(self) -> dict:
        return {
            "label": self.label,
            "parts": [dict(r) for r in self.db.execute("SELECT * FROM parts ORDER BY part_number").fetchall()],
            "work_orders": [dict(r) for r in self.db.execute("SELECT * FROM work_orders ORDER BY id DESC").fetchall()],
        }


RECORDS = LocalRecords(LOGS / "records.sqlite3")


# ----------------------------------------------------------------------------
# Metrics: every turn the browser measures is appended to logs/turns.jsonl
# ----------------------------------------------------------------------------
class Metrics:
    def __init__(self, path: Path):
        self.path = path
        self.rows: list[dict] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    self.rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    def add(self, row: dict) -> None:
        row = {**row, "ts": round(time.time(), 3)}
        self.rows.append(row)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def reset(self) -> None:
        if self.path.exists():
            self.path.replace(self.path.with_name(f"turns-{int(time.time())}.jsonl"))
        self.rows = []

    @staticmethod
    def _pct(vals: list[float], p: float) -> int | None:
        if not vals:
            return None
        v = sorted(vals)
        k = max(0, min(len(v) - 1, int(round(p / 100 * len(v) + 0.4999)) - 1))
        return int(round(v[k]))

    def _block(self, vals: list[float]) -> dict:
        return {"n": len(vals), "p50": self._pct(vals, 50), "p90": self._pct(vals, 90), "p95": self._pct(vals, 95),
                "max": int(round(max(vals))) if vals else None}

    def summary(self) -> dict:
        turns = [r for r in self.rows if r.get("kind") == "turn" and isinstance(r.get("first_audio_ms"), (int, float))]
        out: dict = {"turns": {}}
        for mode in ("ptt", "auto", "text"):
            out["turns"][mode] = self._block([r["first_audio_ms"] for r in turns if r.get("mode") == mode and not r.get("tool")])
        out["turns"]["voice"] = self._block([r["first_audio_ms"] for r in turns if r.get("mode") in ("ptt", "auto") and not r.get("tool")])
        out["turns"]["after_tool"] = self._block([r["first_audio_ms"] for r in turns if r.get("tool")])
        out["gemini"] = self._block([r["gemini_ms"] for r in turns if isinstance(r.get("gemini_ms"), (int, float)) and not r.get("tool")])
        out["barge"] = self._block([r["ms"] for r in self.rows if r.get("kind") == "barge" and isinstance(r.get("ms"), (int, float))])
        out["writes"] = {"committed": sum(1 for r in self.rows if r.get("kind") == "commit"),
                         "blocked_unconfirmed": sum(1 for r in self.rows if r.get("kind") == "reject")}
        out["langs"] = sorted({r.get("lang") for r in turns if r.get("lang")})
        return out


METRICS = Metrics(LOGS / "turns.jsonl")


# ----------------------------------------------------------------------------
# Gemini client, prompt, tools
# ----------------------------------------------------------------------------
def make_client() -> tuple[genai.Client, str]:
    load_dotenv(ROOT / ".env", override=True)
    if os.getenv("USTAAD_BACKEND", "").lower() in ("agent-platform", "enterprise", "vertex"):
        return (genai.Client(vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"],
                             location=os.getenv("GOOGLE_CLOUD_LOCATION", "asia-south1")),
                "Gemini Enterprise Agent Platform")
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("No API key found. Set GEMINI_API_KEY (in ustaad\\.env on a laptop, or as an environment "
                           "variable on the server) and connect again.")
    # The Live endpoint is served on v1beta; this SDK version defaults to v1, which has no Live route.
    return genai.Client(api_key=key, http_options=types.HttpOptions(api_version="v1beta")), "Gemini Developer API"


ALLOWED_MODELS = ("gemini-3.8-live", "gemini-4-live")  # selectable from the app for side-by-side timing
MIN_PTT_FRAMES = 12  # 240 ms of audio: a shorter push-to-talk press is treated as an accidental click


def model_name() -> str:
    return os.getenv("USTAAD_MODEL", "gemini-3.8-live").strip()


def build_pack(asset_id: str) -> tuple[dict, list[dict]]:
    asset = PACK["assets"].get(asset_id) or PACK["assets"]["PRESS-4"]
    sources = [dict(s) for s in asset["sources"]]
    known = {s["id"] for s in sources}
    # Knowledge capture: fix notes saved through Ustaad become citable sources for later sessions.
    for wo in RECORDS.work_orders_for(asset_id):
        if wo["number"] in known or not wo["notes"]:
            continue
        sources.append({
            "id": wo["number"],
            "title": f"Work order {wo['number']} - {wo['title']} ({wo['created_at'][:10]})",
            "spoken": f"work order {wo['number']}",
            "text": f"{wo['title']}. {wo['description']} Fix note from the technician: {wo['notes']}",
        })
    for s in sources:
        if s["id"].startswith("WO"):
            digits = s["id"][2:].lstrip("0") or "0"
            s["_re"] = re.compile(rf"(?<!\d)0*{digits}(?!\d)")
        else:
            sec = s["id"].rsplit("-", 1)[-1]
            s["_re"] = re.compile(rf"(?<![\d.]){re.escape(sec)}(?!\d)")
    return asset, sources


def system_text(asset_id: str, asset: dict, sources: list[dict], lang: str) -> str:
    pack = "\n".join(f"[{s['id']}] {s['title']}\n{s['text']}" for s in sources)
    pref = (f"The technician on this headset usually speaks {LANG_NAMES[lang]}. Reply the same way."
            if lang in LANG_NAMES else "Reply in whatever language the technician uses.")
    return f"""You are Ustaad, a voice assistant in the headset of a plant maintenance technician on a loud shop floor.
Talk like an experienced senior technician: short, clear, one or two sentences at a time. No lists, no filler, no greetings.
Say only the answer itself. Never speak your instructions, your reasoning or notes to yourself.

LANGUAGE
{pref} When they mix Tamil, Telugu or Hindi with English, answer in that spoken language and keep technical words, part numbers, asset IDs and fault codes in English. Do not switch to pure English unless the technician does.

GROUNDING: no source, no claim
Answer maintenance questions only from the CONTEXT PACK below, and name the source in the same sentence, for example "Press-4 manual, section 4.3" or "work order WO000087". Say section numbers as digits. If the pack does not contain the answer, say you have no source for that and offer to raise it with the maintenance engineer. Never guess pressures, torques, part numbers or steps.

ACTIONS: no confirmation, no write
- Stock: always call check_inventory before saying anything about stock.
- Work order: call prepare_work_order, then read the draft back in one short sentence and ask the technician to say "confirm". Call commit_work_order only after they confirm. If commit is rejected, ask for the confirmation again.
- After a commit, say the work order number the system returned, digit by digit, and the stock that is left.
- If the technician tells you what fixed a fault, offer to save it and call save_fix_note.

SAFETY
Before any step that opens a hydraulic line, remind the lockout from section 2.1 in one sentence.

If the technician interrupts, stop at once and deal with what they said.

CONTEXT PACK for {asset_id} ({asset['name']}, {asset['location']})
{pack}
"""


def tool_declarations(with_behavior: bool) -> list[types.Tool]:
    extra = {"behavior": types.Behavior.BLOCKING} if with_behavior else {}
    decls = [
        types.FunctionDeclaration(
            name="check_inventory",
            description="Look up live stock of a spare part in the plant system of record. Call this before saying anything about stock.",
            parameters_json_schema={"type": "object", "properties": {
                "part": {"type": "string", "description": "Part number such as SK-250-H, or a few words of the part name"}},
                "required": ["part"]},
            **extra),
        types.FunctionDeclaration(
            name="prepare_work_order",
            description="Draft a work order for the technician to confirm. Nothing is written yet. Returns a draft_id and the text to read back.",
            parameters_json_schema={"type": "object", "properties": {
                "asset_id": {"type": "string", "description": "Asset ID, for example PRESS-4"},
                "title": {"type": "string", "description": "Short English title, for example 'E-204 main hydraulic pressure low'"},
                "description": {"type": "string", "description": "One or two English sentences: symptom, what was checked, what is needed"},
                "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
                "part_number": {"type": "string", "description": "Spare part to issue to this work order, if any"},
                "quantity": {"type": "integer", "description": "How many of the part to issue"}},
                "required": ["asset_id", "title", "description", "priority"]},
            **extra),
        types.FunctionDeclaration(
            name="commit_work_order",
            description="Write the confirmed draft to the system of record and issue the part. The gateway rejects this unless the technician has confirmed after the read-back.",
            parameters_json_schema={"type": "object", "properties": {
                "draft_id": {"type": "string"}}, "required": ["draft_id"]},
            **extra),
        types.FunctionDeclaration(
            name="save_fix_note",
            description="Save what fixed the fault as a note on a work order, so the next technician can be told about it.",
            parameters_json_schema={"type": "object", "properties": {
                "work_order_number": {"type": "string", "description": "For example WO000088"},
                "note": {"type": "string", "description": "The fix, in one or two plain English sentences"}},
                "required": ["work_order_number", "note"]},
            **extra),
    ]
    return [types.Tool(function_declarations=decls)]


def build_config(mode: str, lang: str, sys_text: str, level: int) -> types.LiveConnectConfig:
    tx = {}
    if level == 0:
        tx = {"custom_vocabulary": VOCAB}
        if lang in LANG_CODES:
            tx["language_codes"] = LANG_CODES[lang]
    if mode == "ptt":
        aad = types.AutomaticActivityDetection(disabled=True)
    else:
        aad = types.AutomaticActivityDetection(
            disabled=False,
            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
            silence_duration_ms=int(os.getenv("USTAAD_SILENCE_MS", "350")),
        )
    kwargs = dict(
        response_modalities=["AUDIO"],
        system_instruction=types.Content(parts=[types.Part(text=sys_text)]),
        tools=tool_declarations(with_behavior=level <= 1),
        input_audio_transcription=types.AudioTranscriptionConfig(**tx),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=aad),
    )
    voice = os.getenv("USTAAD_VOICE", "").strip()
    if voice:
        kwargs["speech_config"] = types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)))
    return types.LiveConnectConfig(**kwargs)


LEVEL_NOTES = {0: "transcription language hints + plant vocabulary + blocking tools",
               1: "blocking tools (transcription hints not accepted by this model/API)",
               2: "basic config (hints and tool behaviour not accepted by this model/API)"}


# ----------------------------------------------------------------------------
# One browser connection = one Gemini Live session
# ----------------------------------------------------------------------------
class Session:
    def __init__(self, ws: WebSocket):
        self.ws = ws
        q = ws.query_params
        self.mode = "auto" if q.get("mode") == "auto" else "ptt"
        self.lang = q.get("lang", "auto")
        self.asset_id = (q.get("asset") or "PRESS-4").upper()
        self.model_req = (q.get("model") or "").strip()
        self.asset, self.sources = build_pack(self.asset_id)
        self.draft: dict | None = None
        self.cancelled: set[str] = set()
        self.t_end: float | None = None      # when the end of the user's turn was forwarded to Gemini
        self.out_text = ""                   # output transcript of the current model turn
        self.cited: set[str] = set()
        self.alive = True
        self.ptt_pending = False             # button is down, start marker not yet forwarded
        self.ptt_open = False                # start marker forwarded, end marker still owed
        self.ptt_frames = 0
        self.ptt_buf: list[bytes] = []       # first frames of a press, held until it is long enough to be speech

    async def send(self, obj: dict) -> None:
        if not self.alive:
            return
        try:
            await self.ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            self.alive = False

    async def run(self) -> None:
        try:
            client, backend = make_client()
        except Exception as e:  # missing key etc.
            await self.send({"type": "error", "message": str(e)})
            return
        sys_text = system_text(self.asset_id, self.asset, self.sources, self.lang)
        model = self.model_req if self.model_req in ALLOWED_MODELS else model_name()
        last_err = None
        for level in (0, 1, 2):
            started = False
            try:
                cfg = build_config(self.mode, self.lang, sys_text, level)
                async with client.aio.live.connect(model=model, config=cfg) as live:
                    started = True
                    await self.send({"type": "ready", "model": model, "backend": backend, "mode": self.mode,
                                     "lang": self.lang, "config": LEVEL_NOTES[level], "asset": self.asset_id,
                                     "asset_name": self.asset["name"], "records": RECORDS.label})
                    await self.send({"type": "pack", "sources": [
                        {"id": s["id"], "title": s["title"], "text": s["text"]} for s in self.sources]})
                    await self.pump(live)
                return
            except Exception as e:
                last_err = e
                if started or not self.alive:
                    break
        if self.alive and last_err is not None:
            await self.send({"type": "error", "message": f"{type(last_err).__name__}: {str(last_err)[:600]}"})

    async def pump(self, live) -> None:
        up = asyncio.create_task(self.uplink(live))
        down = asyncio.create_task(self.downlink(live))
        done, pending = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc and self.alive:
                await self.send({"type": "error", "message": f"{type(exc).__name__}: {str(exc)[:600]}"})

    # ---- browser -> Gemini -------------------------------------------------
    async def uplink(self, live) -> None:
        while True:
            msg = await self.ws.receive()
            if msg["type"] == "websocket.disconnect":
                self.alive = False
                return
            data = msg.get("bytes")
            if data is not None:
                if self.mode == "ptt":
                    # Gemini rejects a turn that has start and end markers but no audio (error 1007), so the
                    # start marker is only forwarded once the first audio frame of a press has arrived.
                    if self.ptt_pending:
                        # A press shorter than MIN_PTT_FRAMES is an accidental click, not speech, so the first
                        # frames are held back until the press has lasted that long.
                        self.ptt_buf.append(data)
                        if len(self.ptt_buf) < MIN_PTT_FRAMES:
                            continue
                        await live.send_realtime_input(activity_start=types.ActivityStart())
                        for chunk in self.ptt_buf:
                            await live.send_realtime_input(
                                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"))
                        self.ptt_frames, self.ptt_buf = len(self.ptt_buf), []
                        self.ptt_pending, self.ptt_open = False, True
                        continue
                    if not self.ptt_open:
                        continue
                    self.ptt_frames += 1
                await live.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
                continue
            text = msg.get("text")
            if not text:
                continue
            m = json.loads(text)
            t = m.get("type")
            if t == "activity_start":
                self.t_end = None
                if not self.ptt_open and not self.ptt_pending:
                    self.ptt_pending, self.ptt_buf = True, []
            elif t == "activity_end":
                if self.ptt_open:
                    self.ptt_open = False
                    await live.send_realtime_input(activity_end=types.ActivityEnd())
                    self.t_end = time.perf_counter()
                    await self.send({"type": "ptt", "frames": self.ptt_frames})
                else:
                    # Nothing reached Gemini: no audio arrived at all, or the press was too short to be speech.
                    heard = len(self.ptt_buf)
                    self.ptt_pending, self.ptt_buf = False, []
                    await self.send({"type": "no_audio", "frames": heard})
            elif t == "text":
                body = str(m.get("text", ""))[:500]
                self.note_user_text(body)
                # Typed text must go without activity markers; the API rejects text inside them (error 1007).
                await live.send_realtime_input(text=body)
                self.t_end = time.perf_counter()
            elif t == "confirm_tap":
                d = self.draft
                if d and not d["committed"] and not d["cancelled"] and not d["confirmed"] and m.get("draft_id") == d["id"]:
                    d["confirmed"], d["confirmed_via"] = True, "tap"
                    await self.send({"type": "confirmed", "draft_id": d["id"], "via": "tap"})
                    # The model cannot see the screen, so tell it; otherwise the write waits for another spoken
                    # word. Text must not go inside an open push-to-talk turn (error 1007).
                    if not self.ptt_open:
                        await live.send_realtime_input(
                            text=f"[Screen] The technician tapped Confirm for draft {d['id']}. "
                                 "Call commit_work_order now and tell them the result.")
                        self.t_end = time.perf_counter()
            elif t == "metric":
                m.pop("type", None)
                METRICS.add(m)

    def note_user_text(self, text: str) -> None:
        """Server-side confirmation gate: only speech heard after the read-back can confirm a draft."""
        d = self.draft
        if not d or d["committed"] or d["cancelled"] or not d["readback_done"]:
            return
        if CANCEL_RE.search(text):
            d["cancelled"] = True
            asyncio.create_task(self.send({"type": "draft_cancelled", "draft_id": d["id"]}))
        elif CONFIRM_RE.search(text) and not d["confirmed"]:
            d["confirmed"], d["confirmed_via"] = True, "voice"
            asyncio.create_task(self.send({"type": "confirmed", "draft_id": d["id"], "via": "voice"}))

    # ---- Gemini -> browser -------------------------------------------------
    async def downlink(self, live) -> None:
        while self.alive:
            got = 0
            async for m in live.receive():
                got += 1
                sc = m.server_content
                if sc is not None:
                    if sc.model_turn and sc.model_turn.parts:
                        for p in sc.model_turn.parts:
                            blob = getattr(p, "inline_data", None)
                            if blob is not None and blob.data:
                                if self.t_end is not None:
                                    ms = round((time.perf_counter() - self.t_end) * 1000)
                                    self.t_end = None
                                    await self.send({"type": "server_timing", "model_ms": ms})
                                try:
                                    await self.ws.send_bytes(blob.data)
                                except Exception:
                                    self.alive = False
                                    return
                    if sc.input_transcription and sc.input_transcription.text:
                        txt = sc.input_transcription.text
                        self.note_user_text(txt)
                        await self.send({"type": "in_tx", "text": txt})
                    if sc.output_transcription and sc.output_transcription.text:
                        txt = sc.output_transcription.text
                        self.out_text += txt
                        await self.send({"type": "out_tx", "text": txt})
                        await self.check_citations()
                    if sc.interrupted:
                        self.out_text = ""
                        await self.send({"type": "interrupted"})
                    if sc.turn_complete:
                        if self.draft and not self.draft["readback_done"]:
                            self.draft["readback_done"] = True
                        self.out_text = ""
                        self.cited = set()
                        await self.send({"type": "turn_complete"})
                if m.tool_call and m.tool_call.function_calls:
                    for fc in m.tool_call.function_calls:
                        asyncio.create_task(self.run_tool(live, fc))
                if m.tool_call_cancellation and m.tool_call_cancellation.ids:
                    self.cancelled.update(m.tool_call_cancellation.ids)
                    await self.send({"type": "tool_cancelled", "ids": list(m.tool_call_cancellation.ids)})
                if m.go_away is not None:
                    await self.send({"type": "notice", "message": "Gemini session is about to end; reconnect to continue."})
            if got == 0:
                return

    async def check_citations(self) -> None:
        t = self.out_text.lower()
        t = re.sub(r"\s*(point|புள்ளி|పాయింట్|पॉइंट)\s*", ".", t)
        t = re.sub(r"(?<=\d)\s*\.\s*(?=\d)", ".", t)
        new = [s for s in self.sources if s["id"] not in self.cited and s["_re"].search(t)]
        if new:
            self.cited.update(s["id"] for s in new)
            await self.send({"type": "cited", "ids": [s["id"] for s in new]})

    async def run_tool(self, live, fc) -> None:
        t0 = time.perf_counter()
        name, args = fc.name, dict(fc.args or {})
        await self.send({"type": "tool_call", "name": name, "args": args})
        handler = getattr(self, "tool_" + name, None)
        try:
            result = await handler(args) if handler else {"ok": False, "error": f"Unknown tool {name}"}
        except Exception as e:
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        ms = round((time.perf_counter() - t0) * 1000)
        await self.send({"type": "tool_result", "name": name, "ms": ms, "result": result})
        if fc.id in self.cancelled or not self.alive:
            return
        try:
            await live.send_tool_response(
                function_responses=[types.FunctionResponse(id=fc.id, name=name, response=result)])
        except Exception as e:
            await self.send({"type": "error", "message": f"tool response failed: {e}"})

    # ---- tools ---------------------------------------------------------------
    async def tool_check_inventory(self, args: dict) -> dict:
        p = RECORDS.find_part(str(args.get("part", "")))
        if not p:
            return {"found": False, "message": "No such part in the system of record. Ask for the part number."}
        return {"found": True, "part_number": p["part_number"], "name": p["name"], "quantity_in_stock": p["quantity"],
                "location": p["location"], "read_from": RECORDS.label}

    async def tool_prepare_work_order(self, args: dict) -> dict:
        asset_id = str(args.get("asset_id") or self.asset_id).upper().replace(" ", "")
        priority = str(args.get("priority") or "MEDIUM").upper()
        if priority not in ("LOW", "MEDIUM", "HIGH"):
            priority = "MEDIUM"
        part, qty = None, 0
        if args.get("part_number"):
            part = RECORDS.find_part(str(args["part_number"]))
            if not part:
                return {"ok": False, "error": f"Part {args['part_number']} is not in the system of record. Ask the technician for the part number."}
            try:
                qty = max(1, int(args.get("quantity") or 1))
            except (TypeError, ValueError):
                qty = 1
            if part["quantity"] < qty:
                return {"ok": False, "error": f"Only {part['quantity']} of {part['part_number']} in stock, {qty} requested. Tell the technician and ask what to do.",
                        "quantity_in_stock": part["quantity"]}
        d = {"id": "D-" + uuid.uuid4().hex[:6].upper(), "asset_id": asset_id,
             "title": str(args.get("title") or "Maintenance request")[:120],
             "description": str(args.get("description") or "")[:600], "priority": priority,
             "part_number": part["part_number"] if part else None, "part_name": part["name"] if part else None,
             "quantity": qty, "readback_done": False, "confirmed": False, "confirmed_via": None,
             "cancelled": False, "committed": False, "result": None}
        self.draft = d
        pub = {k: d[k] for k in ("id", "asset_id", "title", "description", "priority", "part_number", "part_name", "quantity")}
        await self.send({"type": "draft", "draft": pub})
        return {"ok": True, "draft_id": d["id"], "draft": pub,
                "next_step": "Read this draft back in one short sentence in the technician's language and ask them to say confirm. Do not call commit_work_order before they confirm."}

    async def tool_commit_work_order(self, args: dict) -> dict:
        d = self.draft
        if not d:
            return {"ok": False, "error": "No draft exists. Call prepare_work_order first."}
        if d["committed"]:
            return {**d["result"], "duplicate_request": True}
        deadline = time.monotonic() + 2.5
        while not d["confirmed"] and not d["cancelled"] and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if d["cancelled"]:
            return {"ok": False, "error": "The technician cancelled this draft. Nothing was written."}
        if not d["confirmed"]:
            METRICS.add({"kind": "reject", "draft_id": d["id"]})
            await self.send({"type": "commit_rejected", "draft_id": d["id"]})
            return {"ok": False, "error": "REJECTED by the gateway: the technician has not confirmed after the read-back. Read the draft back and ask them to say confirm."}
        try:
            wo = RECORDS.commit_work_order(
                idem_key=d["id"], asset_id=d["asset_id"], title=d["title"], description=d["description"],
                priority=d["priority"], part_number=d["part_number"], quantity=d["quantity"],
                created_by=f"Ustaad voice ({d['confirmed_via']} confirmation)")
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        stock_after = None
        if d["part_number"]:
            p = RECORDS.find_part(d["part_number"])
            stock_after = p["quantity"] if p else None
        d["committed"] = True
        d["result"] = {"ok": True, "work_order_number": wo["number"], "status": wo["status"],
                       "part_issued": d["part_number"], "quantity_issued": d["quantity"],
                       "stock_left": stock_after, "verified_by_reading_the_record_back": True,
                       "next_step": "Tell the technician the work order number digit by digit and the stock left."}
        METRICS.add({"kind": "commit", "work_order": wo["number"], "via": d["confirmed_via"]})
        await self.send({"type": "committed", "draft_id": d["id"], "work_order": wo, "stock_left": stock_after,
                         "via": d["confirmed_via"]})
        return d["result"]

    async def tool_save_fix_note(self, args: dict) -> dict:
        number = re.sub(r"[^A-Z0-9]", "", str(args.get("work_order_number", "")).upper())
        if number.isdigit():
            number = f"WO{int(number):06d}"
        note = str(args.get("note", "")).strip()[:500]
        if not note:
            return {"ok": False, "error": "Empty note."}
        wo = RECORDS.add_note(number, note)
        if not wo:
            return {"ok": False, "error": f"Work order {number} not found."}
        await self.send({"type": "note_saved", "work_order": wo})
        return {"ok": True, "work_order_number": wo["number"], "saved_note": note}


# ----------------------------------------------------------------------------
# HTTP app
# ----------------------------------------------------------------------------
app = FastAPI(title="Ustaad voice gateway")
app.mount("/static", StaticFiles(directory=WEB), name="static")
NO_CACHE = {"Cache-Control": "no-store"}


@app.get("/")
async def index():
    return FileResponse(WEB / "index.html", headers=NO_CACHE)


@app.get("/js/{name}")
async def js(name: str):
    # Served explicitly so the type is always JavaScript and nothing is cached between runs.
    if name not in ("app.js", "worklets.js"):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(WEB / name, media_type="application/javascript", headers=NO_CACHE)


@app.get("/cmms")
async def cmms_page():
    return FileResponse(WEB / "cmms.html", headers=NO_CACHE)


@app.get("/noise")
async def noise_page():
    return FileResponse(WEB / "noise.html", headers=NO_CACHE)


@app.get("/api/health")
async def health():
    load_dotenv(ROOT / ".env", override=True)
    return {"key_present": bool((os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()),
            "model": model_name(), "records": RECORDS.label}


@app.get("/api/metrics")
async def metrics():
    return JSONResponse(METRICS.summary(), headers=NO_CACHE)


@app.post("/api/metrics/reset")
async def metrics_reset():
    METRICS.reset()
    return {"ok": True}


@app.get("/api/cmms/state")
async def cmms_state():
    return JSONResponse(RECORDS.state(), headers=NO_CACHE)


@app.post("/api/cmms/reset")
async def cmms_reset():
    RECORDS.reset()
    return {"ok": True}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    session = Session(ws)
    try:
        await session.run()
    finally:
        session.alive = False
        try:
            await ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    # Container hosts such as Cloud Run pass the port in PORT; the Dockerfile sets USTAAD_HOST=0.0.0.0.
    uvicorn.run(app, host=os.getenv("USTAAD_HOST", "127.0.0.1"),
                port=int(os.getenv("PORT") or os.getenv("USTAAD_PORT", "8000")), log_level="info")
