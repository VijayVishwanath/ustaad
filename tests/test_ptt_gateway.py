"""Regression tests for the gateway's push-to-talk and confirm-tap handling.

Covers the crash reported from the first voice trial (Gemini error 1007 on a press that carried no audio),
accidental short clicks on the talk button, and the on-screen Confirm button.

Runs the gateway's own uplink code against a stand-in Live session that records what would be sent to
Gemini. No network and no API credit needed.

    .venv\\Scripts\\python tests\\test_ptt_gateway.py
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


class FakeBrowserSocket:
    """Plays the browser's side of the WebSocket: a fixed list of messages, then a disconnect."""

    def __init__(self, messages):
        self.query_params = {"mode": "ptt", "lang": "en", "asset": "PRESS-4"}
        self._messages = list(messages)
        self.sent = []

    async def receive(self):
        return self._messages.pop(0) if self._messages else {"type": "websocket.disconnect"}

    async def send_text(self, text):
        self.sent.append(json.loads(text))


class FakeLive:
    """Records, in order, what the gateway forwards to Gemini."""

    def __init__(self):
        self.calls = []

    async def send_realtime_input(self, **kw):
        self.calls.extend(kw.keys())


def note(kind, **extra):
    return {"type": "websocket.receive", "text": json.dumps({"type": kind, **extra})}


def draft():
    return {"id": "D-1", "committed": False, "cancelled": False, "confirmed": False, "confirmed_via": None,
            "readback_done": True}


def turn(n):
    return ["activity_start"] + ["audio"] * n + ["activity_end"]


FRAME = {"type": "websocket.receive", "bytes": b"\x01\x00" * 320}   # one 20 ms frame of 16 kHz PCM
START, END, TAP = note("activity_start"), note("activity_end"), note("confirm_tap", draft_id="D-1")

CASES = [
    # name, messages from the browser, draft on the session, expected calls to Gemini, expected notes to the browser
    ("press and release with no audio at all (the reported crash)", [START, END], None, [], ["no_audio"]),
    ("normal press with 30 frames of speech", [START] + [FRAME] * 30 + [END], None, turn(30), ["ptt"]),
    ("press of exactly 12 frames (240 ms) is forwarded", [START] + [FRAME] * 12 + [END], None, turn(12), ["ptt"]),
    ("accidental click of 11 frames never reaches Gemini", [START] + [FRAME] * 11 + [END], None, [], ["no_audio"]),
    ("audio that arrives while the button is up is ignored", [FRAME] * 3, None, [], []),
    ("empty press followed by a real one", [START, END, START] + [FRAME] * 20 + [END], None, turn(20), ["no_audio", "ptt"]),
    ("short click followed by a real press",
     [START] + [FRAME] * 4 + [END, START] + [FRAME] * 20 + [END], None, turn(20), ["no_audio", "ptt"]),
    ("button pressed twice before any audio starts one turn, not two",
     [START, START] + [FRAME] * 15 + [END], None, turn(15), ["ptt"]),
    ("typed text goes to Gemini without activity markers", [note("text", text="hello")], None, ["text"], []),
    ("tap on Confirm tells the model to commit", [TAP], draft, ["text"], ["confirmed"]),
    ("second tap on Confirm is ignored", [TAP, TAP], draft, ["text"], ["confirmed"]),
    ("tap on Confirm while the talk button is held sends no text into the open turn",
     [START] + [FRAME] * 12 + [TAP, END], draft, turn(12), ["confirmed", "ptt"]),
    ("tap on Confirm with no draft does nothing", [TAP], None, [], []),
]


async def forwarded(messages, make_draft):
    ws, live = FakeBrowserSocket(messages), FakeLive()
    session = server.Session(ws)
    session.draft = make_draft() if make_draft else None
    await session.uplink(live)
    await asyncio.sleep(0)
    return live.calls, [m["type"] for m in ws.sent]


def never_empty(calls):
    """Gemini must never see a start marker immediately followed by an end marker."""
    return all(not (a == "activity_start" and b == "activity_end") for a, b in zip(calls, calls[1:]))


async def main() -> int:
    failed = 0
    for name, messages, make_draft, want_calls, want_notes in CASES:
        calls, notes = await forwarded(messages, make_draft)
        ok = calls == want_calls and notes == want_notes and never_empty(calls)
        failed += not ok
        print(("PASS  " if ok else "FAIL  ") + name)
        if not ok:
            print(f"        to Gemini: {calls}\n        expected:  {want_calls}\n        to browser: {notes}, expected {want_notes}")
    print(f"{len(CASES) - failed} of {len(CASES)} gateway cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
