// Audio worklets for Ustaad. Capture runs in a 16 kHz context, playback in a 24 kHz context.

// Mic -> 20 ms frames of 16-bit PCM (320 samples at 16 kHz), plus the frame's RMS level.
class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Int16Array(320);
    this.n = 0;
    this.sum = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      const s = Math.max(-1, Math.min(1, ch[i]));
      this.buf[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      this.sum += s * s;
      if (this.n === 320) {
        const out = this.buf.slice(0);
        this.port.postMessage({ pcm: out.buffer, rms: Math.sqrt(this.sum / 320) }, [out.buffer]);
        this.n = 0;
        this.sum = 0;
      }
    }
    return true;
  }
}
registerProcessor('capture', CaptureProcessor);

// Queue player with instant flush (barge-in) and a smoothed gain (ducking).
class PlayerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.q = [];
    this.off = 0;
    this.playing = false;
    this.gain = 1;
    this.target = 1;
    this.port.onmessage = (e) => {
      const m = e.data;
      if (m.type === 'push') {
        this.q.push(m.samples);
      } else if (m.type === 'flush') {
        this.q = [];
        this.off = 0;
        this.playing = false;
        this.audible = false;
        this.port.postMessage({ type: 'flushed' });
      } else if (m.type === 'gain') {
        this.target = m.value;
      }
    };
  }
  process(_inputs, outputs) {
    const out = outputs[0][0];
    let i = 0;
    while (i < out.length && this.q.length) {
      const cur = this.q[0];
      const n = Math.min(cur.length - this.off, out.length - i);
      for (let k = 0; k < n; k++) {
        this.gain += (this.target - this.gain) * 0.01;
        const v = cur[this.off + k];
        out[i + k] = v * this.gain;
        // First sample above -40 dBFS of an answer: this is what "first audio" is timed against.
        if (!this.audible && (v > 0.01 || v < -0.01)) { this.audible = true; this.port.postMessage({ type: 'audible' }); }
      }
      i += n;
      this.off += n;
      if (this.off >= cur.length) {
        this.q.shift();
        this.off = 0;
      }
    }
    if (i > 0 && !this.playing) {
      this.playing = true;
      this.port.postMessage({ type: 'started' });
    } else if (i === 0 && this.playing && !this.q.length) {
      this.playing = false;
      this.audible = false;
      this.port.postMessage({ type: 'drained' });
    }
    return true;
  }
}
registerProcessor('player', PlayerProcessor);
