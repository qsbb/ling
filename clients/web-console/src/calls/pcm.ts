export const micHz = 16000;
export const speakerHz = 24000;
const header = 16;
const micSamples = micHz / 50;
const speakerSamples = speakerHz / 50;

export function encodeMic(id: number, seq: number, pcm: Int16Array): ArrayBuffer {
  if (!id || pcm.length !== micSamples) throw new RangeError('invalid microphone packet');
  const data = new ArrayBuffer(header + pcm.length * 2);
  const view = new DataView(data);
  view.setUint32(0, id);
  view.setUint32(4, seq);
  view.setBigUint64(8, BigInt(seq) * BigInt(micSamples));
  for (let n = 0; n < pcm.length; ++n) view.setInt16(header + n * 2, pcm[n]!, true);
  return data;
}

export class Downlink {
  received = 0;
  seq = 0;
  end: number | null = null;

  constructor(readonly id: number) {}

  decode(data: ArrayBuffer): Int16Array | null {
    if (data.byteLength <= header || data.byteLength % 2 || data.byteLength > header + speakerSamples * 2) {
      throw new RangeError('invalid speaker packet');
    }
    const view = new DataView(data);
    if (view.getUint32(0) !== this.id || view.getUint32(4) < this.seq) return null;
    if (this.end !== null || view.getUint32(4) !== this.seq || view.getBigUint64(8) !== BigInt(this.received)) {
      throw new RangeError('non-contiguous audio');
    }
    const pcm = new Int16Array((data.byteLength - header) / 2);
    for (let n = 0; n < pcm.length; ++n) pcm[n] = view.getInt16(header + n * 2, true);
    this.seq += 1;
    this.received += pcm.length;
    return pcm;
  }

  finish(total: number) {
    if (total !== this.received || this.end !== null) throw new RangeError('invalid end');
    this.end = total;
  }
}

/** Each sample spans an interval in units of 1/(micHz * hardwareHz) seconds.
 * Fractional overlap is retained across worklet quanta, including at 44.1 kHz. */
export class Capture {
  private left: number;
  private sum = 0;
  private next = 0;
  private packet = new Int16Array(micSamples);
  sequence = 0;

  constructor(readonly hz: number, readonly id: number) {
    this.left = hz;
  }

  push(input: Float32Array, send: (pcm: Int16Array, level: number) => void): void {
    for (const sample of input) {
      let span = micHz;
      while (span > 0) {
        const weight = Math.min(this.left, span);
        this.sum += sample * weight;
        this.left -= weight;
        span -= weight;
        if (this.left !== 0) continue;
        this.packet[this.next++] = Math.max(-32768, Math.min(32767, Math.round(this.sum * 32768 / this.hz)));
        this.sum = 0;
        this.left = this.hz;
        if (this.next === micSamples) {
          let power = 0;
          for (const x of this.packet) power += x * x;
          send(this.packet, Math.sqrt(power / micSamples) / 32768);
          this.sequence += 1;
          this.packet = new Int16Array(micSamples);
          this.next = 0;
        }
      }
    }
  }
}

/** Tentative, local pause only. No recognition or turn acceptance from loudness. */
export class HoldGate {
  private baseline = 0.003;
  private voiced = 0;
  private quiet = 0;
  private latched = false;

  sample(level: number, audible: boolean): boolean {
    const above = level > Math.max(0.014, this.baseline * 3.5);
    if (!above) {
      this.baseline = 0.96 * this.baseline + 0.04 * level;
      this.voiced = 0;
      if (++this.quiet >= 6) this.latched = false;
      return false;
    }
    this.quiet = 0;
    if (++this.voiced < 3 || this.latched) return false;
    this.latched = true;
    return audible;
  }
}

/** Renders 24 kHz source samples onto the output clock. A hold never discards queued PCM. */
export class RenderQueue {
  private packets: Int16Array[] = [];
  private offset = 0;
  private phase = 0;
  held = false;
  cursor = 0;
  available = 0;

  constructor(readonly hz: number, readonly id: number) {}

  append(data: Int16Array): void {
    this.available += data.length;
    this.packets.push(data);
  }

  render(output: Float32Array): number {
    output.fill(0);
    if (this.held) return 0;
    let written = 0;
    while (written < output.length && this.packets.length) {
      const head = this.packets[0]!;
      const sample = head[this.offset]!;
      const next = head[this.offset + 1] ?? this.packets[1]?.[0] ?? sample;
      output[written++] = (sample + (next - sample) * this.phase / this.hz) / 32768;
      this.phase += speakerHz;
      while (this.phase >= this.hz && this.packets.length) {
        this.phase -= this.hz;
        this.available -= 1;
        this.cursor += 1;
        this.offset += 1;
        if (this.offset === this.packets[0]!.length) {
          this.packets.shift();
          this.offset = 0;
        }
      }
    }
    return written;
  }
}

/** Worklet reports rendered marks. Only the device output timestamp can retire them. */
export class SpeakerClock {
  private marks: { time: number; until: number }[] = [];
  played = 0;
  private rendered = 0;

  mark(time: number, until: number, sent: number): void {
    if (!Number.isFinite(time) || !Number.isSafeInteger(until) || until <= this.rendered || until > sent) return;
    if (time < (this.marks.at(-1)?.time ?? 0)) return;
    this.marks.push({ time, until });
    this.rendered = until;
  }

  read(deviceTime: number): number {
    while (this.marks.length && this.marks[0]!.time <= deviceTime) {
      this.played = this.marks.shift()!.until;
    }
    return this.played;
  }
}
