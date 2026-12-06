"""End-to-end voice test for Ustaad. Playwright drives Microsoft Edge with a simulated microphone.

What it does
  1. Builds a "microphone recording": synthesized English speech (Windows System.Speech) placed on a known
     timeline and written to tests/out/mic_timeline.wav.
  2. Checks the gateway on its own: a press with no audio, and a tap on the on-screen Confirm button.
  3. Starts Edge with Chromium's fake capture device playing that file, so the audio takes the same route
     as a headset microphone: getUserMedia -> capture worklet -> WebSocket -> gateway -> Gemini Live ->
     playback worklet.
  4. Holds and releases the Space key (push-to-talk) around each utterance and checks what the app does:
     transcript, first-audio time, barge-in, tool call, work-order draft, spoken confirmation, the committed
     work order in the system of record, and that a very short tap is ignored.

Run it while the app is running on http://127.0.0.1:8000:
    .venv\\Scripts\\python tests\\e2e_voice.py                  (add --headless to hide the window)
    .venv\\Scripts\\python tests\\e2e_voice.py --model gemini-4-live

Do not click or type in the test window while it runs. It talks to the real Gemini Live API for about
90 seconds of conversation, so it spends a little API credit. Demo data and measurements are reset before
and after the run unless --keep is given.
Exit code: 0 all checks passed, 1 a check failed, 2 the conversation could not run (Gemini refused the key).
"""
from __future__ import annotations

import argparse
import array
import asyncio
import json
import re
import subprocess
import sys
import time
import urllib.request
import wave
from pathlib import Path

import websockets
from playwright.async_api import async_playwright
from websockets.exceptions import ConnectionClosed

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "out"
HOST = "127.0.0.1:8000"
GATEWAY_WS = f"ws://{HOST}/ws?mode=ptt&lang=en&asset=PRESS-4"
SR = 48000

UTTS = {
    "mic": "Microphone check.",
    "u1": "Press four is showing error E 2 0 4. What should I check first?",
    "u2": "Is the seal kit in stock?",
    "u3": "Create a high priority work order to replace the seal kit on press four.",
    "u4": "Yes, confirm.",
    "u5": "What torque for the seal kit bolts?",
}
MIC_AT = 3.0     # the check phrase plays this long after the microphone opens; the test syncs its clock on it
LEAD = 10.0      # first question starts here
GAP = {"u1": 4.5, "u2": 11.0, "u3": 18.0, "u4": 16.0}    # silence left after each utterance for the answer
TAP_AFTER_U4 = 10.0
TAIL = 45.0

ONSET_JS = """() => new Promise((resolve) => {
  const t0 = performance.now();
  const id = setInterval(() => {
    if (S.speechRun >= 3) { clearInterval(id); resolve(performance.now() - S.onsetTs); }
    else if (performance.now() - t0 > 24000) { clearInterval(id); resolve(-1); }
  }, 4);
})"""

# Keeps a person's mouse out of the run: the test itself only uses the keyboard after pressing Connect.
LOCK_JS = """() => {
  const o = document.createElement('div'); o.id = 'e2e-lock';
  o.style.cssText = 'position:fixed;inset:0;z-index:99999;cursor:not-allowed';
  const b = document.createElement('div');
  b.textContent = 'Automated test running: please do not click or type in this window';
  b.style.cssText = 'position:fixed;top:10px;left:50%;transform:translateX(-50%);background:#fbbf24;color:#111;padding:8px 18px;border-radius:999px;font:600 14px system-ui';
  o.appendChild(b); document.body.appendChild(o);
}"""

# Used only when the conversation cannot run: opens the microphone the way the app does, through the app's own
# capture worklet, and reports what arrived.
PROBE_JS = """async () => {
  const s = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  const c = new AudioContext({ sampleRate: 16000 });
  await c.audioWorklet.addModule('/js/worklets.js');
  const n = new AudioWorkletNode(c, 'capture', { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
  let frames = 0, peak = 0, loud = 0;
  n.port.onmessage = (e) => { frames++; if (e.data.rms > peak) peak = e.data.rms; if (e.data.rms > 0.012) loud++; };
  const g = c.createGain(); g.gain.value = 0;
  c.createMediaStreamSource(s).connect(n); n.connect(g); g.connect(c.destination);
  await new Promise((r) => setTimeout(r, 5500));
  s.getTracks().forEach((t) => t.stop()); await c.close();
  return { frames, loud, peakDb: Math.round(20 * Math.log10(Math.max(peak, 1e-5))) };
}"""

DOM_JS = """() => ({
  fa: $('fa').textContent, fa2: $('fa2').textContent, barge: $('barge').textContent, status: $('status').textContent,
  cited: [...document.querySelectorAll('.src.cited .st')].map((e) => e.textContent),
  wo: (document.querySelector('#draft .wo') || {}).textContent || null,
  log: [...document.querySelectorAll('#log .msg')].map((e) => e.querySelector('b').textContent + ': ' + e.querySelector('span').textContent),
  tools: [...document.querySelectorAll('#tools .tool')].map((e) => e.textContent),
})"""


class Stopped(Exception):
    pass


# ------------------------------------------------------------------ the simulated microphone
def synthesize() -> None:
    ps = ["Add-Type -AssemblyName System.Speech",
          "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(48000, "
          "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)"]
    for name, text in UTTS.items():
        ps += [f"$s.SetOutputToWaveFile('{OUT / (name + '.wav')}', $f)", f"$s.Speak('{text}')"]
    ps += ["$s.SetOutputToNull()", "$s.Dispose()"]
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(ps)], check=True)


def load(name: str) -> array.array:
    with wave.open(str(OUT / f"{name}.wav"), "rb") as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    if sw != 2:
        raise SystemExit(f"{name}.wav is not 16-bit audio")
    if ch == 2:
        a = a[::2]
    if sr != SR:
        a = array.array("h", (a[min(len(a) - 1, int(i * sr / SR))] for i in range(int(len(a) * SR / sr))))
    loud = [i for i, v in enumerate(a) if abs(v) > 500]
    if not loud:
        raise SystemExit(f"{name}.wav is silent")
    return a[max(0, loud[0] - 480): loud[-1] + 480]      # trim silence, keep 10 ms either side


def build_timeline() -> tuple[Path, dict[str, tuple[float, float]]]:
    OUT.mkdir(parents=True, exist_ok=True)
    synthesize()
    clips = {n: load(n) for n in UTTS}
    at, t = {"mic": MIC_AT}, LEAD
    for n in ("u1", "u2", "u3", "u4", "u5"):
        at[n] = t
        t += len(clips[n]) / SR + GAP.get(n, 0.0)
    total = int((t + TAIL) * SR)
    mono = array.array("h", bytes(2 * total))
    for n, clip in clips.items():
        s = int(at[n] * SR)
        mono[s:s + len(clip)] = clip
    stereo = array.array("h", bytes(4 * total))
    stereo[0::2] = mono
    stereo[1::2] = mono
    path = OUT / "mic_timeline.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(stereo.tobytes())
    return path, {n: (at[n], len(clips[n]) / SR) for n in clips}


# ------------------------------------------------------------------ helpers
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never send localhost through a proxy


def http(path: str, method: str = "GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method, data=b"" if method == "POST" else None)
    with _opener.open(req, timeout=10) as r:
        body = r.read().decode("utf-8")
    return json.loads(body) if body.strip() else None


def reset_demo_data() -> None:
    http("/api/cmms/reset", "POST")
    http("/api/metrics/reset", "POST")


def stock_of(state: dict, part: str = "SK-250-H"):
    return next((p["quantity"] for p in state["parts"] if p["part_number"] == part), None)


async def until(pred, timeout: float):
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        v = pred()
        if v:
            return v
        await asyncio.sleep(0.02)
    return pred()


class Recorder:
    """Everything the app and the gateway say to each other, with arrival times."""

    def __init__(self):
        self.rx, self.tx, self.console = [], [], []
        self.rx_audio = self.tx_audio = 0

    def hook(self, ws) -> None:
        if "/ws?" not in ws.url:
            return

        def on_rx(p):
            if isinstance(p, (bytes, bytearray)):
                self.rx_audio += 1
                return
            try:
                self.rx.append((time.perf_counter(), json.loads(p)))
            except ValueError:
                pass

        def on_tx(p):
            if isinstance(p, (bytes, bytearray)):
                self.tx_audio += 1
                return
            try:
                self.tx.append((time.perf_counter(), json.loads(p)))
            except ValueError:
                pass

        ws.on("framereceived", on_rx)
        ws.on("framesent", on_tx)
        ws.on("close", lambda *_: self.rx.append((time.perf_counter(), {"type": "_closed"})))

    def got(self, kind: str, a: float = 0.0, b: float = float("inf")) -> list[dict]:
        return [m for t, m in self.rx if a <= t < b and m.get("type") == kind]

    def sent(self, kind: str, a: float = 0.0, b: float = float("inf")) -> list[dict]:
        return [m for t, m in self.tx if a <= t < b and m.get("type") == "metric" and m.get("kind") == kind]

    def text(self, kind: str, a: float, b: float) -> str:
        return "".join(m.get("text", "") for m in self.got(kind, a, b)).strip()


# ------------------------------------------------------------------ gateway-only checks (no browser)
class Gateway:
    """A bare WebSocket client standing in for the app."""

    def __init__(self, ws):
        self.ws, self.seen, self.audio = ws, {}, False

    @property
    def error(self):
        return (self.seen.get("error") or {}).get("message")

    async def send(self, **message) -> None:
        await self.ws.send(json.dumps(message))

    async def drain(self, seconds: float, stop) -> None:
        end = time.perf_counter() + seconds
        while time.perf_counter() < end and not stop():
            try:
                m = await asyncio.wait_for(self.ws.recv(), 0.3)
            except asyncio.TimeoutError:
                continue
            except ConnectionClosed:
                return
            if isinstance(m, (bytes, bytearray)):
                self.audio = True
            else:
                j = json.loads(m)
                self.seen[j.get("type")] = j

    async def ready(self) -> str | None:
        await self.drain(30, lambda: "ready" in self.seen or self.error)
        await self.drain(1.5, lambda: self.error)          # a refusal such as "no credit" can follow 'ready'
        return self.error or (None if "ready" in self.seen else "the gateway never became ready")


async def gateway_empty_press() -> dict:
    """Press and release with no audio in between: the case that used to end the session with error 1007."""
    out = {"no_audio": False, "answered_after": False, "error": None}
    async with websockets.connect(GATEWAY_WS, max_size=None, proxy=None) as ws:
        g = Gateway(ws)
        out["error"] = await g.ready()
        if out["error"]:
            return out
        await g.send(type="activity_start")
        await asyncio.sleep(0.4)
        await g.send(type="activity_end")
        await g.drain(3, lambda: "no_audio" in g.seen or g.error)
        out["no_audio"], out["error"] = "no_audio" in g.seen, g.error
        if out["error"]:
            return out
        g.audio = False
        await g.send(type="text", text="In five words or fewer: which machine is this?")
        await g.drain(15, lambda: g.audio or g.error)
        out["answered_after"], out["error"] = g.audio, g.error
    return out


async def gateway_tap_confirm() -> dict:
    """Typed request, draft, then a tap on Confirm: the write has to follow without another word."""
    out = {"draft": None, "committed": False, "via": None, "number": None, "ms": None, "audio": False, "error": None}
    async with websockets.connect(GATEWAY_WS, max_size=None, proxy=None) as ws:
        g = Gateway(ws)
        out["error"] = await g.ready()
        if out["error"]:
            return out
        await g.send(type="text", text="Create a high priority work order to replace the seal kit on press four, using one seal kit.")
        await g.drain(25, lambda: "draft" in g.seen or g.error)
        if "draft" not in g.seen:
            out["error"] = g.error or "no draft was prepared for the typed request"
            return out
        out["draft"] = g.seen["draft"]["draft"]["id"]
        await g.drain(1.0, lambda: False)                  # let the read-back start, as it would for a person
        t0 = time.perf_counter()
        await g.send(type="confirm_tap", draft_id=out["draft"])
        await g.drain(20, lambda: "committed" in g.seen or g.error)
        c = g.seen.get("committed")
        if c:
            out.update(committed=True, via=c.get("via"), number=c["work_order"]["number"],
                       ms=round((time.perf_counter() - t0) * 1000))
            g.audio = False
            await g.drain(6, lambda: g.audio or g.error)   # the spoken result
            out["audio"] = g.audio
        out["error"] = g.error
    return out


# ------------------------------------------------------------------ the run
async def run(args: argparse.Namespace) -> int:
    print("Building the simulated microphone recording...", flush=True)
    wav, tl = build_timeline()
    checks: list[dict] = []
    result: dict = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "timeline_s": {k: [round(a, 2), round(d, 2)] for k, (a, d) in tl.items()}, "checks": checks}

    def check(name: str, ok, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(("PASS  " if ok else "FAIL  ") + name, flush=True)
        if detail:
            print("        " + detail, flush=True)

    def finish(code: int) -> int:
        result["exit_code"] = code
        (OUT / "e2e_result.json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
        passed = sum(c["ok"] for c in checks)
        print(f"\n{passed} of {len(checks)} checks passed. Details: {OUT / 'e2e_result.json'}", flush=True)
        return code

    reset_demo_data()
    print("\nGateway checks (no browser)", flush=True)
    g = await gateway_empty_press()
    refused = g["error"] if g["error"] and "1007" not in g["error"] else None
    if refused:
        print("BLOCKED Gemini refused the session: " + refused, flush=True)
    else:
        check("Gateway: a press with no audio is reported to the app, not forwarded to Gemini",
              g["no_audio"] and not g["error"], g["error"] or "gateway answered 'no_audio' and the session stayed open")
        check("Gateway: the session still answers after the empty press", g["answered_after"])
        tap = await gateway_tap_confirm()
        result["tap_confirm"] = tap
        check("Gateway: tapping Confirm on the screen writes the work order without another word",
              tap["committed"] and tap["via"] == "tap" and not tap["error"],
              tap["error"] or f"draft {tap['draft']} written as {tap['number']} {tap['ms']} ms after the tap; "
                              f"spoken result followed: {tap['audio']}")
        reset_demo_data()
    before = http("/api/cmms/state")

    print("\nBrowser check: Edge with a simulated microphone, driven by Playwright", flush=True)
    R = Recorder()
    mk: dict = {}
    zero = 0.0
    stopped = None
    dom: dict = {}
    mid = None
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=args.headless, args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-audio-capture={wav}", "--autoplay-policy=no-user-gesture-required"])
        ctx = await browser.new_context(viewport={"width": 1360, "height": 1040}, permissions=["microphone"])
        page = await ctx.new_page()
        page.on("console", lambda m: R.console.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: R.console.append(f"page error: {e}"))
        page.on("websocket", R.hook)
        await page.goto(f"http://{HOST}/")
        await page.select_option("#lang", "en")
        if args.model:
            await page.select_option("#model", args.model)
        await page.click("#connect")
        t_click = time.perf_counter()
        sync = asyncio.create_task(page.evaluate(ONSET_JS))
        await page.evaluate(LOCK_JS)

        async def watch() -> None:
            while not (R.got("error") or R.got("_closed")):
                await asyncio.sleep(0.05)

        stopper = asyncio.create_task(watch())

        async def sleep_until(t: float) -> None:
            while True:
                if stopper.done():
                    raise Stopped("the session ended")
                d = t - time.perf_counter()
                if d <= 0:
                    return
                await asyncio.sleep(min(d, 0.05))

        def start(n: str) -> float:
            return zero + tl[n][0]

        def end(n: str) -> float:
            return zero + tl[n][0] + tl[n][1]

        async def say(n: str, k: int) -> None:
            """Hold Space from just before the utterance until just after it."""
            await sleep_until(start(n) - 0.45)
            mk[f"speaking{k}"] = await page.evaluate("S.agentSpeaking")
            await page.keyboard.down("Space")
            mk[f"p{k}"] = time.perf_counter()
            await sleep_until(end(n) + 0.30)
            await page.keyboard.up("Space")
            mk[f"r{k}"] = time.perf_counter()

        async def shot(name: str) -> None:
            await page.evaluate("document.getElementById('e2e-lock').style.display = 'none'")
            await page.screenshot(path=str(OUT / name), full_page=True)
            await page.evaluate("document.getElementById('e2e-lock').style.display = ''")

        try:
            done, _ = await asyncio.wait({sync, stopper}, timeout=25, return_when=asyncio.FIRST_COMPLETED)
            t_sync = time.perf_counter()
            if stopper in done:
                raise Stopped("the session ended")
            lag = sync.result() if sync in done else -1
            if lag is None or lag < 0:
                raise Stopped("the check phrase from the simulated microphone was never detected")
            zero = t_sync - lag / 1000 - tl["mic"][0]
            frames = await page.evaluate("S.frames")
            check("Simulated microphone reaches the app (audio frames arrive, check phrase detected)", frames > 20,
                  f"{frames} frames of 20 ms so far; phrase detected {t_sync - t_click:.1f} s after Connect")
            await until(lambda: R.got("ready") or stopper.done(), max(0.1, start("u1") - 0.9 - time.perf_counter()))
            if stopper.done():
                raise Stopped("the session ended")
            if not R.got("ready"):
                raise Stopped("the Gemini session was not ready in time for the first question")
            ready = R.got("ready")[0]
            result["session"] = {k: ready.get(k) for k in ("model", "backend", "mode", "lang", "config")}
            print(f"Session: {result['session']}", flush=True)

            await say("u1", 1)
            # Turn 2 interrupts the answer: press once the agent has been speaking for 1.8 s.
            latest, spoke = start("u2") - 0.45, None
            while time.perf_counter() < latest:
                if stopper.done():
                    raise Stopped("the session ended")
                if await page.evaluate("S.agentSpeaking"):
                    spoke = spoke or time.perf_counter()
                    if time.perf_counter() - spoke >= 1.8:
                        break
                await asyncio.sleep(0.04)
            mk["speaking2"] = await page.evaluate("S.agentSpeaking")
            await page.keyboard.down("Space")
            mk["p2"] = time.perf_counter()
            await sleep_until(end("u2") + 0.30)
            await page.keyboard.up("Space")
            mk["r2"] = time.perf_counter()

            await say("u3", 3)
            await until(lambda: R.got("draft", mk["r3"]) or stopper.done(), max(0.1, start("u4") - 1.5 - time.perf_counter()))
            mid = await asyncio.to_thread(http, "/api/cmms/state")
            await say("u4", 4)
            await until(lambda: R.got("committed", mk["p4"]) or stopper.done(), 8)
            await shot("e2e_committed.png")

            await sleep_until(end("u4") + TAP_AFTER_U4)
            await page.keyboard.down("Space")
            mk["tap"] = time.perf_counter()
            await asyncio.sleep(0.07)
            await page.keyboard.up("Space")

            await say("u5", 5)
            await until(lambda: R.got("turn_complete", mk["r5"]) or stopper.done(), 14)
            await asyncio.sleep(1.5)
            dom = await page.evaluate(DOM_JS)
            await shot("e2e_final.png")
        except Stopped as e:
            stopped = str(e)

        if stopped is not None:
            err = R.got("error")
            result["stopped"] = {"why": stopped, "gemini": err[0].get("message") if err else None}
            print("BLOCKED " + stopped + (": " + err[0].get("message", "") if err else ""), flush=True)
            await asyncio.sleep(0.6)
            status = await page.evaluate("document.getElementById('status').textContent")
            check("The app shows the reason on screen instead of failing silently", len(status) > 20 and status != "disconnected",
                  "status line: " + status[:200])
            probe = await page.evaluate(PROBE_JS)
            check("Simulated microphone reaches the app's capture worklet (opened without Gemini)",
                  probe["frames"] > 100 and probe["peakDb"] > -35,
                  f"{probe['frames']} frames of 20 ms in 5.5 s, {probe['loud']} of them speech, peak {probe['peakDb']} dBFS")
            await shot("e2e_blocked.png")
        stopper.cancel()
        if not sync.done():
            sync.cancel()
        await asyncio.gather(sync, stopper, return_exceptions=True)
        await browser.close()

    result["events"] = [[round(t - zero, 2), m] for t, m in R.rx if m.get("type") != "pack"]
    result["console_errors"] = R.console
    if stopped is not None:
        if not args.keep:
            reset_demo_data()
        return finish(2)

    # ---- what happened in each turn
    far = float("inf")
    bounds = {1: (mk["p1"], mk["r1"], mk["p2"]), 2: (mk["p2"], mk["r2"], mk["p3"]), 3: (mk["p3"], mk["r3"], mk["p4"]),
              4: (mk["p4"], mk["r4"], mk["tap"]), 5: (mk["p5"], mk["r5"], far)}
    turns = {}
    for k, (pressed, released, nxt) in bounds.items():
        m = R.sent("turn", released, nxt)
        turns[k] = {"heard": R.text("in_tx", pressed, nxt), "said": R.text("out_tx", released, nxt),
                    "first_audio_ms": m[0].get("first_audio_ms") if m else None, "received_ms": m[0].get("rx_ms") if m else None,
                    "gemini_ms": m[0].get("gemini_ms") if m else None,
                    "tools": [x.get("name") for x in R.got("tool_call", released, nxt)]}
    result["turns"] = turns
    t1, t2, t3, t4, t5 = (turns[k] for k in range(1, 6))

    def timing(t: dict) -> str:
        return f"first audio {t['first_audio_ms']} ms after key release (bytes at {t['received_ms']} ms, Gemini {t['gemini_ms']} ms)"

    check("Turn 1: Gemini heard the fault question through the microphone path",
          re.search(r"204|error", t1["heard"], re.I), f'heard: "{t1["heard"]}"')
    check("Turn 1: a spoken answer came back and first audio was timed",
          t1["first_audio_ms"] is not None and t1["said"], f'{timing(t1)}; said: "{t1["said"][:170]}"')
    barge = R.sent("barge", mk["p2"], mk["r2"])
    check("Barge-in: pressing the key mid-answer silenced the agent", mk["speaking2"] and barge,
          f"agent was speaking: {mk['speaking2']}; silent {barge[0].get('ms') if barge else '?'} ms after the key press; "
          f"Gemini reported the interruption: {bool(R.got('interrupted', mk['p2'], mk['p3']))}")
    check("Turn 2: the stock question ran check_inventory", "check_inventory" in t2["tools"],
          f'heard: "{t2["heard"]}"; {timing(t2)}; said: "{t2["said"][:170]}"')
    check("Turn 3: a work-order draft was prepared and nothing was written yet",
          R.got("draft", mk["r3"], mk["p4"]) and mid and len(mid["work_orders"]) == len(before["work_orders"]),
          f'heard: "{t3["heard"]}"; tools: {t3["tools"]}; said: "{t3["said"][:170]}"')
    conf = R.got("confirmed", mk["r3"])
    check('Turn 4: the spoken "Yes, confirm" was accepted as the confirmation',
          len(conf) == 1 and conf[0].get("via") == "voice" and R.got("confirmed", mk["p4"]),
          f'heard: "{t4["heard"]}"; confirmations seen: {[c.get("via") for c in conf]}')
    after = http("/api/cmms/state")
    old = {w["number"] for w in before["work_orders"]}
    new = [w for w in after["work_orders"] if w["number"] not in old]
    check("Turn 4: the work order was written once and read back from the system of record",
          len(R.got("committed", mk["p4"])) == 1 and len(new) == 1,
          f"{new[0]['number'] if new else 'no new work order'}; SK-250-H stock {stock_of(before)} -> {stock_of(after)}; "
          f'{timing(t4)}; said: "{t4["said"][:170]}"')
    ended = [m for t, m in R.rx if t >= mk["tap"] and m.get("type") in ("error", "_closed")]
    tapped = [m for t, m in R.rx if mk["tap"] <= t < mk["p5"] and m.get("type") in ("ptt", "no_audio")]
    stray = R.text("out_tx", mk["tap"], mk["p5"])
    check("A very short tap on the key is ignored and does not end the session",
          not ended and tapped and tapped[0].get("type") == "no_audio" and not stray,
          f"gateway said: {tapped[0] if tapped else 'nothing'}; agent said in response: '{stray}'")
    check("Turn 5 (after the tap): the question was answered", t5["said"] and t5["first_audio_ms"] is not None,
          f'heard: "{t5["heard"]}"; {timing(t5)}; said: "{t5["said"][:170]}"')
    cited = sorted({i for _, m in R.rx if m.get("type") == "cited" for i in m.get("ids", [])})
    check("Answers named their source and the evidence cards lit up", cited and dom.get("cited"),
          f"cited: {cited}; cards lit: {dom.get('cited')}")
    check("No JavaScript errors in the page", not R.console, "; ".join(R.console[:3]))

    result["dom"] = dom
    result["metrics"] = http("/api/metrics")
    result["audio_frames"] = {"sent_to_gateway": R.tx_audio, "received_from_gateway": R.rx_audio}
    direct = [t["first_audio_ms"] for t in (t1, t5) if t["first_audio_ms"] is not None]
    tool = [t["first_audio_ms"] for t in (t2, t3, t4) if t["first_audio_ms"] is not None]
    print(f"\nFirst audio, direct answers: {direct} ms (target: under 800). After a tool call: {tool} ms.", flush=True)
    print(f"Screen at the end: first audio '{dom.get('fa')}', barge-in '{dom.get('barge')}', work order {dom.get('wo')}", flush=True)
    if not args.keep:
        reset_demo_data()
    return finish(0 if all(c["ok"] for c in checks) else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="End-to-end voice test for Ustaad (Playwright + Edge + simulated microphone)")
    ap.add_argument("--model", default=None, help="Live model to select in the app, for example gemini-4-live")
    ap.add_argument("--headless", action="store_true", help="do not show the browser window")
    ap.add_argument("--keep", action="store_true", help="keep the demo data and measurements from this run")
    sys.exit(asyncio.run(run(ap.parse_args())))
