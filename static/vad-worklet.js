/*
 * Continuous PCM capture for Tsunagi. Runs on the audio thread, accumulates the
 * mic input into ~20ms mono Float32 chunks, computes each chunk's RMS energy,
 * and posts {rms, frame} to the main thread. The main thread owns buffering,
 * the level meter, and (Phase B) voice-activity detection.
 *
 * This replaces MediaRecorder: we keep raw PCM so we can (a) retain pre-roll for
 * VAD and (b) resample cleanly (anti-aliased) instead of nearest-neighbor.
 */
class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._buf = [];
    this._target = Math.max(1, Math.round(sampleRate * 0.02)); // ~20ms
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch && ch.length) {
      for (let i = 0; i < ch.length; i++) this._buf.push(ch[i]);
      while (this._buf.length >= this._target) {
        const frame = new Float32Array(this._buf.splice(0, this._target));
        let sum = 0;
        for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
        const rms = Math.sqrt(sum / frame.length);
        this.port.postMessage({ rms, frame }, [frame.buffer]);
      }
    }
    return true; // keep processor alive
  }
}
registerProcessor("capture-processor", CaptureProcessor);
