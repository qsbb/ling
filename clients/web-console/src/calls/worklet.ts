import { Capture, HoldGate, RenderQueue, encodeMic } from './pcm';

declare const sampleRate: number;
declare const currentFrame: number;
declare class AudioWorkletProcessor { readonly port: MessagePort; }
declare function registerProcessor(name: string, processor: typeof AudioWorkletProcessor): void;

class Duplex extends AudioWorkletProcessor {
  private output?: RenderQueue;
  private mic?: Capture;
  private gate = new HoldGate();
  private reported = 0;

  constructor() {
    super();
    this.port.onmessage = ({ data: m }) => {
      if (m.type === 'open') {
        this.output = new RenderQueue(sampleRate, m.id);
        this.reported = 0;
      } else if (m.type === 'mic') {
        this.mic = m.id ? new Capture(sampleRate, m.id) : undefined;
        this.gate = new HoldGate();
      } else if (this.output && m.id === this.output.id) {
        if (m.type === 'pcm') this.output.append(m.pcm);
        if (m.type === 'resume') this.output.held = false;
        if (m.type === 'cut') this.output = undefined;
      }
    };
  }

  process(inputs: Float32Array[][], outputs: Float32Array[][]): boolean {
    const speaker = this.output;
    const input = inputs[0]?.[0];
    const mic = this.mic;
    if (input && mic) {
      mic.push(input, (pcm, level) => {
        const speaking = !!speaker && speaker.cursor > 0 && !speaker.held;
        if (this.gate.sample(level, speaking) && speaker) {
          speaker.held = true;
          this.port.postMessage({ type: 'hold', id: speaker.id });
        }
        const data = encodeMic(mic.id, mic.sequence, pcm);
        this.port.postMessage({ type: 'mic', id: mic.id, data }, [data]);
      });
    }
    const output = outputs[0]?.[0];
    if (speaker && output) {
      const written = speaker.render(output);
      if (written && (speaker.cursor - this.reported >= 240 || speaker.available === 0)) {
        this.reported = speaker.cursor;
        this.port.postMessage({
          type: 'rendered', id: speaker.id, until: speaker.cursor, time: (currentFrame + written) / sampleRate,
        });
      }
    }
    return true;
  }
}

registerProcessor('ling-duplex', Duplex);
