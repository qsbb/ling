import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { Capture, Downlink, HoldGate, RenderQueue, SpeakerClock, encodeMic } from './pcm';

describe('通话音频时钟', () => {
  it.each([24000, 44100, 48000, 96000])('在 %i Hz 跨帧收发没有累积漂移，暂停保留余音', hz => {
    const uplink = new Capture(hz, 19);
    const packets: ArrayBuffer[] = [];
    const mic = new Float32Array(hz).fill(-0.25);
    for (let i = 0; i < mic.length; i += 128) {
      uplink.push(mic.subarray(i, i + 128), pcm => packets.push(encodeMic(uplink.id, uplink.sequence, pcm)));
    }
    expect(packets).toHaveLength(50);
    for (const [n, data] of packets.entries()) {
      const view = new DataView(data);
      expect(view.getUint32(0)).toBe(19);
      expect(view.getUint32(4)).toBe(n);
      expect(view.getBigUint64(8)).toBe(BigInt(320 * n));
      expect(view.getInt16(16, true)).toBe(-8192);
    }
    const output = new RenderQueue(hz, 1);
    for (let i = 0; i < 50; ++i) output.append(new Int16Array(480).fill(16384));
    const sound = new Float32Array(128);
    let written = output.render(sound);
    expect(sound[0]).toBeCloseTo(.5);
    const cursor = output.cursor;
    output.held = true;
    expect(output.render(sound)).toBe(0);
    expect(output.cursor).toBe(cursor);
    expect(sound.every(x => x === 0)).toBe(true);
    output.held = false;
    while (output.available && written < hz + 128) written += output.render(sound);
    expect(written).toBe(hz);
    expect(output.cursor).toBe(24000);
  });

  it('读取共享协议样本，高位时标和 PCM 字节序一致', () => {
    type AudioVector = { stream_id: number; seq: number; start_sample: number; pcm_i16: number[]; hex: string };
    const vectors: { protocol: string; audio_vectors: AudioVector[] } = JSON.parse(
      readFileSync(new URL('../../../../contracts/voice-calls/vectors.json', import.meta.url), 'utf8'),
    );
    expect(vectors.protocol).toBe('ling.call.v1');
    expect(vectors.audio_vectors.some(v => v.start_sample > 0xffff_ffff)).toBe(true);
    for (const v of vectors.audio_vectors) {
      expect(v.hex).toMatch(/^(?:[0-9a-f]{2})+$/i);
      const buf = Uint8Array.from(v.hex.match(/../g) ?? [], hex => parseInt(hex, 16));
      const frame = new Downlink(v.stream_id);
      frame.received = v.start_sample;
      frame.seq = v.seq;
      expect(Array.from(frame.decode(buf.buffer)!)).toEqual(v.pcm_i16);
      expect(frame.decode(buf.buffer)).toBeNull();
      expect(frame.received).toEqual(v.start_sample + v.pcm_i16.length);
    }
  });

  it('识别断包、过时流号和越界结尾', () => {
    const frame = new Downlink(2);
    expect(frame.decode(encodeMic(1, 0, new Int16Array(320)))).toBeNull();
    expect(() => frame.decode(encodeMic(2, 1, new Int16Array(320)))).toThrow();
    expect(() => frame.finish(222)).toThrow();
    expect(frame.received).toBe(0);
  });

  it('渲染队列进度领先于声卡，后退和越界时标不会增加已播范围', () => {
    const clock = new SpeakerClock();
    clock.mark(1.10, 480, 960);
    clock.mark(1.12, 960, 960);
    clock.mark(1.14, 1200, 960);
    expect(clock.read(1.09)).toBe(0);
    expect(clock.read(1.11)).toBe(480);
    expect(clock.read(.86)).toBe(480);
    expect(clock.read(2)).toBe(960);
  });

  it('单次碰撞不会暂停，持续讲话只暂停一次', () => {
    const gate = new HoldGate();
    expect([.03,.001,.08,.09,.10,.1,.08].map(n => gate.sample(n,true)))
      .toEqual([false,false,false,false,true,false,false]);
    for (let i = 0; i < 6; i++) gate.sample(0,true);
    expect([.06,.06,.06].map(n => gate.sample(n,true))).toEqual([false,false,true]);
  });
});
