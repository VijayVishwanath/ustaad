'use strict';
// Ustaad technician app: push-to-talk / hands-free voice, measured first-audio latency, barge-in,
// evidence cards and the confirm-before-write card.

const $ = (id) => document.getElementById(id);
const now = () => performance.now();
const S = {
  ws: null, capCtx: null, playCtx: null, player: null, stream: null,
  mode: 'ptt', lang: 'auto', connected: false,
  sending: false, pttDown: false, dropAudio: false, agentSpeaking: false, respOpen: false,
  turn: null, lastSpeechTs: 0, noiseFloor: 0.004, speechRun: 0, onsetTs: 0,
  ducked: false, duckTimer: null, bargeTs: 0, curYou: null, curBot: null, frames: 0, pttFrames: 0, draft: null,
};
const MODE_LABEL = { ptt: 'push-to-talk', auto: 'hands-free', text: 'typed' };
const MIN_PTT_FRAMES = 12;   // 240 ms, same as the gateway: a shorter press is treated as an accidental click

function send(o) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); }
function outLatMs() { const c = S.playCtx; return c ? (c.outputLatency || c.baseLatency || 0) * 1000 : 0; }
function setStatus(text, cls) { const el = $('status'); el.textContent = text; el.className = 'pill ' + (cls || ''); }
function esc(s) { return String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

// ---------------------------------------------------------------- devices
async function listDevices() {
  const devs = await navigator.mediaDevices.enumerateDevices();
  for (const [sel, kind] of [['mic', 'audioinput'], ['spk', 'audiooutput']]) {
    const el = $(sel); const cur = el.value;
    el.innerHTML = '<option value="">System default</option>';
    devs.filter((d) => d.kind === kind && d.deviceId && d.deviceId !== 'default' && d.deviceId !== 'communications')
      .forEach((d) => { const o = document.createElement('option'); o.value = d.deviceId; o.textContent = d.label || kind; el.appendChild(o); });
    el.value = cur; if (el.value !== cur) el.value = '';
  }
}

// ---------------------------------------------------------------- connect
async function connect() {
  if (S.connected || S.ws) return;
  S.mode = $('mode').value; S.lang = $('lang').value;
  setStatus('starting audio…', 'warn');
  try {
    S.stream = await navigator.mediaDevices.getUserMedia({ audio: {
      deviceId: $('mic').value ? { exact: $('mic').value } : undefined, channelCount: 1,
      echoCancellation: $('aec').checked, noiseSuppression: $('ns').checked, autoGainControl: $('agc').checked } });
  } catch (e) { S.stream = null; S.micError = e.message; }
  if (S.stream) {
    await listDevices();
    S.capCtx = new AudioContext({ sampleRate: 16000 });
    await S.capCtx.audioWorklet.addModule('/js/worklets.js');
    const src = S.capCtx.createMediaStreamSource(S.stream);
    const cap = new AudioWorkletNode(S.capCtx, 'capture', { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
    const mute = S.capCtx.createGain(); mute.gain.value = 0;
    src.connect(cap); cap.connect(mute); mute.connect(S.capCtx.destination);
    cap.port.onmessage = onCapture;
  }

  S.playCtx = new AudioContext({ sampleRate: 24000, latencyHint: 'interactive' });
  await S.playCtx.audioWorklet.addModule('/js/worklets.js');
  S.player = new AudioWorkletNode(S.playCtx, 'player', { numberOfInputs: 0, numberOfOutputs: 1, outputChannelCount: [1] });
  S.player.connect(S.playCtx.destination);
  S.player.port.onmessage = onPlayer;
  if ($('spk').value && S.playCtx.setSinkId) { try { await S.playCtx.setSinkId($('spk').value); } catch (e) { /* keep default */ } }
  // Chrome can leave a context suspended when it is created after the permission prompt.
  for (const c of [S.capCtx, S.playCtx]) { if (c && c.state !== 'running') { try { await c.resume(); } catch (e) { /* reported by the watchdog */ } } }
  S.frames = 0;
  setTimeout(() => {
    if (S.stream && S.frames === 0) {
      setStatus(`microphone opened but no audio is arriving (capture ${S.capCtx ? S.capCtx.state : 'closed'}). Pick the headset in the Microphone list and reconnect.`, 'bad');
    }
  }, 2500);

  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  S.ws = new WebSocket(`${proto}://${location.host}/ws?mode=${S.mode}&lang=${S.lang}&asset=PRESS-4&model=${$('model').value}`);
  S.ws.binaryType = 'arraybuffer';
  S.ws.onmessage = onWs;
  S.ws.onclose = () => { teardown(); setStatus(S.fatal || 'disconnected', S.fatal ? 'bad' : ''); S.fatal = null; };
  S.ws.onerror = () => setStatus('connection error', 'bad');
  setStatus('connecting to Gemini…', 'warn');
}

function teardown() {
  S.connected = false; S.sending = false; S.pttDown = false; S.agentSpeaking = false; S.respOpen = false;
  if (S.stream) S.stream.getTracks().forEach((t) => t.stop());
  for (const c of [S.capCtx, S.playCtx]) { if (c && c.state !== 'closed') c.close().catch(() => {}); }
  S.ws = null; S.capCtx = null; S.playCtx = null; S.player = null; S.stream = null;
  $('connect').textContent = 'Connect'; $('ptt').classList.remove('live', 'down');
  document.body.classList.remove('connected');
}
function disconnect() { if (S.ws) S.ws.close(); else teardown(); }

// ---------------------------------------------------------------- capture
function onCapture(e) {
  const { pcm, rms } = e.data; const t = now();
  S.noiseFloor += (rms - S.noiseFloor) * (rms < S.noiseFloor ? 0.3 : 0.004);
  const thr = Math.max(0.012, S.noiseFloor * 2.5);
  const speech = rms > thr;
  if (speech) { S.lastSpeechTs = t; if (++S.speechRun === 1) S.onsetTs = t; } else S.speechRun = 0;
  if (++S.frames % 5 === 0) {
    const db = 20 * Math.log10(Math.max(rms, 1e-5));
    $('lvl').style.width = Math.max(0, Math.min(100, (db + 60) * 1.67)) + '%';
    $('lvl').className = speech ? 'speech' : '';
    $('lvltxt').textContent = db.toFixed(0) + ' dBFS';
  }
  if (!S.ws || S.ws.readyState !== 1 || !S.connected) return;
  if (S.mode === 'auto') {
    S.ws.send(pcm);
    if (S.agentSpeaking && S.speechRun === 3 && $('duck').checked && !S.ducked) localDuck(S.onsetTs);
  } else if (S.sending) {
    S.ws.send(pcm); S.pttFrames++;
  }
}

function localDuck(onset) {
  S.ducked = true; S.bargeTs = onset;
  S.player.port.postMessage({ type: 'gain', value: 0.12 });
  clearTimeout(S.duckTimer);
  S.duckTimer = setTimeout(() => { if (S.ducked) { S.ducked = false; if (S.player) S.player.port.postMessage({ type: 'gain', value: 1 }); } }, 900);
}

// ---------------------------------------------------------------- push-to-talk
function pttDown() {
  if (!S.connected || S.mode !== 'ptt' || S.pttDown || !S.stream) return;
  S.pttDown = true; S.pttFrames = 0; $('ptt').classList.add('down');
  if (S.agentSpeaking || S.respOpen) { S.bargeTs = now(); S.player.port.postMessage({ type: 'flush' }); }
  S.dropAudio = true;            // anything still arriving belongs to the answer being interrupted
  send({ type: 'activity_start' }); S.sending = true;
}
function pttUp() {
  if (!S.pttDown) return;
  S.pttDown = false; $('ptt').classList.remove('down');
  const tRelease = now();
  // Keep the mic open 50 ms past release so the last syllable is not clipped; the clock still starts at release.
  setTimeout(() => {
    S.sending = false; send({ type: 'activity_end' }); S.dropAudio = false; S.respOpen = false;
    if (S.pttFrames < MIN_PTT_FRAMES) notHeard(S.pttFrames);   // the gateway drops such a press too
  }, 50);
  startTurn(tRelease, 'ptt');
}
// A press that carried no audio, or was too short to be speech, never reaches Gemini.
function notHeard(frames) {
  S.turn = null; $('fa').textContent = '—'; $('fa').className = 'big';
  if (frames > 0) {
    $('fa2').textContent = 'that press was too short to be speech';
    setStatus('Too short to be speech. Hold the button (or Space) while you talk, then let go.', 'warn');
  } else {
    $('fa2').textContent = 'nothing was heard while the button was held';
    setStatus('No sound reached the gateway while you held the button. Check the Microphone list and the level bar.', 'bad');
  }
}
function startTurn(tEnd, mode) {
  S.turn = { mode, tEnd, tRx: 0, tPlay: 0, tool: false, geminiMs: null, logged: false };
  $('fa').textContent = '…'; $('fa').className = 'big'; $('fa2').textContent = 'waiting for first audio';
}

// ---------------------------------------------------------------- playback + timing
function onPlayer(e) {
  const m = e.data;
  if (m.type === 'started') {
    S.agentSpeaking = true; document.body.classList.add('speaking');
  } else if (m.type === 'audible') {
    // The clock stops at the first audible sample, not at the first (possibly silent) byte.
    if (S.turn && S.turn.tRx && !S.turn.tPlay) { S.turn.tPlay = now() + outLatMs(); showTurn(); }
  } else if (m.type === 'drained') {
    S.agentSpeaking = false; document.body.classList.remove('speaking');
  } else if (m.type === 'flushed') {
    S.agentSpeaking = false; document.body.classList.remove('speaking');
    // Sound already handed to the audio device still plays out, so the device's output delay is added.
    if (S.bargeTs) { reportBarge(now() - S.bargeTs + outLatMs(), S.mode === 'ptt' ? 'ptt' : 'auto'); S.bargeTs = 0; }
  }
}
function reportBarge(ms, mode) {
  ms = Math.max(0, Math.round(ms));
  $('barge').textContent = `agent silent in ${ms} ms`; $('barge').className = 'mid ok';
  $('barge2').textContent = mode === 'ptt' ? 'from button press to silence in the headset' : 'from your first word to silence (volume dropped after 60 ms)';
  send({ type: 'metric', kind: 'barge', ms, mode, lang: S.lang });
  setTimeout(refreshStats, 300);
}
function showTurn() {
  const t = S.turn; if (!t || !t.tPlay) return;
  const fa = Math.round(t.tPlay - t.tEnd), rx = Math.round(t.tRx - t.tEnd);
  if (t.mode === 'auto' && rx < 120) {
    $('fa').textContent = 'n/a'; $('fa').className = 'big';
    $('fa2').textContent = 'end of speech not detected cleanly; use push-to-talk for timing';
    return;
  }
  $('fa').textContent = fa + ' ms'; $('fa').className = 'big ' + (fa <= 800 ? 'ok' : fa <= 1500 ? 'warn' : 'bad');
  $('fa2').textContent = `received at ${rx} ms` + (t.geminiMs != null ? ` · Gemini ${t.geminiMs} ms` : '')
    + (t.tool ? ' · after a tool call' : '') + ` · ${MODE_LABEL[t.mode]}`;
  if (!t.logged) {
    t.logged = true;
    send({ type: 'metric', kind: 'turn', mode: t.mode, lang: S.lang, first_audio_ms: fa, rx_ms: rx, tool: !!t.tool, gemini_ms: t.geminiMs });
    setTimeout(refreshStats, 300);
  }
}

// ---------------------------------------------------------------- server messages
function onWs(e) {
  if (e.data instanceof ArrayBuffer) {
    if (S.dropAudio || !S.player) return;
    const t = now();
    if (!S.respOpen) {
      S.respOpen = true;
      if (S.mode === 'auto' && !(S.turn && !S.turn.tRx) && t - S.lastSpeechTs < 8000) startTurn(S.lastSpeechTs, 'auto');
      if (S.turn && !S.turn.tRx) S.turn.tRx = t;
    }
    const i16 = new Int16Array(e.data); const f32 = new Float32Array(i16.length);
    for (let i = 0; i < i16.length; i++) f32[i] = i16[i] / 32768;
    S.player.port.postMessage({ type: 'push', samples: f32 }, [f32.buffer]);
    return;
  }
  const m = JSON.parse(e.data);
  switch (m.type) {
    case 'ready':
      S.connected = true; document.body.classList.add('connected');
      $('connect').textContent = 'Disconnect'; $('ptt').classList.toggle('live', S.mode === 'ptt' && !!S.stream);
      if (!S.stream) $('ptt').textContent = 'No microphone. Click the icon left of the address bar, allow Microphone, reload.';
      else $('ptt').textContent = S.mode === 'ptt' ? 'Hold to talk (or hold Space)' : 'Hands-free: just speak';
      if (S.stream) setStatus(`live · ${m.model}`, 'ok');
      else setStatus(`live · ${m.model} · NO MICROPHONE (${S.micError || 'blocked'}) · typed input only`, 'bad');
      $('meta').textContent = `${m.backend} · ${MODE_LABEL[m.mode]} · ${m.config}`;
      $('asset').textContent = `${m.asset} · ${m.asset_name}`;
      $('proofmodel').textContent = m.model;       // the proof panel names the model this session really uses
      break;
    case 'pack': renderPack(m.sources); break;
    case 'in_tx': addText('you', m.text); break;
    case 'out_tx': addText('bot', m.text); break;
    case 'server_timing': if (S.turn && S.turn.geminiMs == null) S.turn.geminiMs = m.model_ms; break;
    case 'interrupted': {
      S.respOpen = false;
      const wasSpeaking = S.agentSpeaking || S.ducked;
      if (S.mode === 'auto' && wasSpeaking && !S.bargeTs && now() - S.onsetTs < 3000) S.bargeTs = S.onsetTs;
      if (S.player) { S.player.port.postMessage({ type: 'flush' }); S.player.port.postMessage({ type: 'gain', value: 1 }); }
      S.ducked = false; clearTimeout(S.duckTimer);
      if (S.curBot) { S.curBot.classList.add('cut'); S.curBot = null; }
      break;
    }
    case 'turn_complete': S.respOpen = false; S.curYou = null; S.curBot = null; break;
    case 'tool_call':
      if (S.turn && !S.turn.tRx) S.turn.tool = true;
      toolLine(`→ ${m.name}(${Object.entries(m.args).map(([k, v]) => `${k}: ${v}`).join(', ')})`);
      break;
    case 'tool_result': toolLine(`← ${m.name} · ${m.ms} ms · ${summarise(m.result)}`, m.result && m.result.ok === false ? 'bad' : 'ok'); break;
    case 'tool_cancelled': toolLine('tool call cancelled by interruption', 'warn'); break;
    case 'draft': renderDraft(m.draft); break;
    case 'confirmed': draftState(`confirmed by ${m.via} · writing…`, 'warn'); break;
    case 'commit_rejected': draftState('write blocked: no confirmation heard', 'bad'); break;
    case 'draft_cancelled': draftState('cancelled by technician · nothing written', 'bad'); break;
    case 'committed': renderCommitted(m); break;
    case 'note_saved': toolLine(`fix note saved on ${m.work_order.number}`, 'ok'); break;
    case 'cited': m.ids.forEach(markCited); break;
    case 'no_audio': notHeard(m.frames || 0); break;
    case 'ptt': if (S.stream) setStatus(`live · heard ${(m.frames * 0.02).toFixed(1)} s of audio`, 'ok'); break;
    case 'notice': setStatus(m.message, 'warn'); break;
    case 'error': {
      // Keep the reason on screen after the socket closes, and say what to do about the common ones.
      let msg = m.message;
      if (/credits are depleted/i.test(msg)) msg = 'Gemini refused the session: this API key has no credit left. Add credit in AI Studio (ai.studio/projects), then press Connect. [' + msg + ']';
      S.fatal = msg; setStatus(msg, 'bad'); addText('sys', msg); break;
    }
  }
}

// ---------------------------------------------------------------- rendering
function addText(role, text) {
  const key = role === 'you' ? 'curYou' : role === 'bot' ? 'curBot' : null;
  let el = key ? S[key] : null;
  if (!el) {
    el = document.createElement('div'); el.className = 'msg ' + role;
    el.innerHTML = `<b>${role === 'you' ? 'Technician' : role === 'bot' ? 'Ustaad' : 'System'}</b><span></span>`;
    $('log').appendChild(el); if (key) S[key] = el;
  }
  el.querySelector('span').textContent += text;
  $('log').scrollTop = $('log').scrollHeight;
}
function toolLine(text, cls) {
  const el = document.createElement('div'); el.className = 'tool ' + (cls || ''); el.textContent = text;
  $('tools').appendChild(el); $('tools').scrollTop = $('tools').scrollHeight;
}
function summarise(r) {
  if (!r) return '';
  if (r.error) return r.error;
  if (r.quantity_in_stock != null) return `${r.part_number}: ${r.quantity_in_stock} in ${r.location}`;
  if (r.work_order_number && r.status) return `${r.work_order_number} ${r.status}` + (r.stock_left != null ? ` · stock left ${r.stock_left}` : '');
  if (r.draft_id) return `draft ${r.draft_id} waiting for confirmation`;
  if (r.saved_note) return 'note saved';
  return r.message || 'ok';
}
function renderPack(sources) {
  $('evidence').innerHTML = '';
  sources.forEach((s) => {
    const el = document.createElement('div'); el.className = 'src'; el.id = 'src-' + s.id;
    el.innerHTML = `<div class="st">${esc(s.title)}</div><div class="sx">${esc(s.text)}</div>`;
    $('evidence').appendChild(el);
  });
  $('grounded').textContent = `${sources.length} sources loaded for this machine`;
  $('grounded').className = 'pill';
}
function markCited(id) {
  const el = $('src-' + id); if (!el) return;
  document.querySelectorAll('.src.cited').forEach((x) => x.classList.remove('fresh'));
  el.classList.add('cited', 'fresh'); el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  $('grounded').textContent = 'Source named: ' + el.querySelector('.st').textContent; $('grounded').className = 'pill ok';
}
function renderDraft(d) {
  S.draft = d;
  $('draft').className = 'card draft pending';
  $('draft').innerHTML = `<h3>Work order draft <small>${esc(d.id)}</small></h3>
    <div class="kv"><span>Asset</span><b>${esc(d.asset_id)}</b><span>Title</span><b>${esc(d.title)}</b>
    <span>Priority</span><b>${esc(d.priority)}</b><span>Part</span><b>${d.part_number ? esc(d.part_number + ' × ' + d.quantity + ' · ' + d.part_name) : 'none'}</b></div>
    <p class="desc">${esc(d.description)}</p>
    <div class="row"><span id="dstate" class="pill warn">nothing written · waiting for “confirm”</span>
    <button id="tap" class="btn">Confirm</button></div>`;
  $('tap').onclick = () => send({ type: 'confirm_tap', draft_id: d.id });
}
function draftState(text, cls) { const el = $('dstate'); if (el) { el.textContent = text; el.className = 'pill ' + cls; } }
function renderCommitted(m) {
  const w = m.work_order;
  $('draft').className = 'card draft done';
  $('draft').innerHTML = `<h3>Written to the system of record</h3>
    <div class="wo">${esc(w.number)}</div>
    <div class="kv"><span>Status</span><b>${esc(w.status)}</b><span>Asset</span><b>${esc(w.asset_id)}</b>
    <span>Part issued</span><b>${w.part_number ? esc(w.part_number + ' × ' + w.part_qty) : 'none'}</b>
    <span>Stock left</span><b>${m.stock_left != null ? m.stock_left : '—'}</b>
    <span>Confirmed by</span><b>${esc(m.via)}</b></div>
    <p class="desc">Record read back after the write. See it on the <a href="/cmms" target="_blank">system-of-record screen</a>.</p>`;
}

// ---------------------------------------------------------------- stats + proof panel
function blk(b) { return b && b.n ? `p50 ${b.p50} ms · p95 ${b.p95} ms · n=${b.n}` : 'no turns yet'; }
async function refreshStats() {
  try {
    const s = await (await fetch('/api/metrics')).json();
    $('stats').innerHTML = `<div><span>Push-to-talk</span><b>${blk(s.turns.ptt)}</b></div>
      <div><span>Hands-free</span><b>${blk(s.turns.auto)}</b></div>
      <div><span>After a tool call</span><b>${blk(s.turns.after_tool)}</b></div>
      <div><span>Barge-in to silence</span><b>${s.barge.n ? `median ${s.barge.p50} ms · max ${s.barge.max} ms · n=${s.barge.n}` : 'none yet'}</b></div>
      <div><span>Writes</span><b>${s.writes.committed} confirmed · ${s.writes.blocked_unconfirmed} blocked without confirmation</b></div>`;
    const v = s.turns.voice;
    $('p-fa').textContent = v.n ? `${v.p50} ms` : '—';
    $('p-fa2').textContent = v.n ? `median first audio · p95 ${v.p95} ms · ${v.n} voice turns` : 'no measured turns yet';
    $('p-ptt').textContent = blk(s.turns.ptt); $('p-auto').textContent = blk(s.turns.auto); $('p-tool').textContent = blk(s.turns.after_tool);
    $('p-gem').textContent = s.gemini.n ? `p50 ${s.gemini.p50} ms · p95 ${s.gemini.p95} ms · n=${s.gemini.n}` : '—';
    $('p-barge').textContent = s.barge.n ? `median ${s.barge.p50} ms · max ${s.barge.max} ms · n=${s.barge.n}` : '—';
    $('p-writes').textContent = `${s.writes.committed} confirmed writes · ${s.writes.blocked_unconfirmed} blocked without confirmation`;
  } catch (e) { /* server restarting */ }
}

// ---------------------------------------------------------------- wiring
$('connect').onclick = () => (S.ws ? disconnect() : connect());
const ptt = $('ptt');
ptt.addEventListener('pointerdown', (e) => { e.preventDefault(); ptt.setPointerCapture(e.pointerId); pttDown(); });
ptt.addEventListener('pointerup', pttUp); ptt.addEventListener('pointercancel', pttUp);
document.addEventListener('keydown', (e) => { if (e.code === 'Space' && !e.repeat && document.activeElement.tagName !== 'INPUT') { e.preventDefault(); pttDown(); } });
document.addEventListener('keyup', (e) => { if (e.code === 'Space' && document.activeElement.tagName !== 'INPUT') { e.preventDefault(); pttUp(); } });
$('textform').addEventListener('submit', (e) => {
  e.preventDefault(); const v = $('text').value.trim(); if (!v || !S.connected) return;
  if (S.agentSpeaking && S.player) S.player.port.postMessage({ type: 'flush' });
  S.curYou = null; S.curBot = null; addText('you', v); S.curYou = null;
  S.respOpen = false; startTurn(now(), 'text'); send({ type: 'text', text: v }); $('text').value = '';
});
$('resetstats').onclick = async () => { await fetch('/api/metrics/reset', { method: 'POST' }); refreshStats(); };
$('proofbtn').onclick = () => { refreshStats(); $('proof').classList.add('show'); };
$('proof').onclick = () => $('proof').classList.remove('show');
navigator.mediaDevices.addEventListener('devicechange', () => listDevices().catch(() => {}));
fetch('/api/health').then((r) => r.json()).then((h) => {
  if (!h.key_present) setStatus('no API key yet: paste it into ustaad\\.env', 'warn');
  $('proofmodel').textContent = h.model;
});
refreshStats();
