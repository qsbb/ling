import type { RefObject } from 'react';

export type ObjectKey = 'phone' | 'computer' | 'cam' | 'art' | 'calendar' | 'books' | 'wardrobe' | 'desk';
export type Camera = { angle: number; zoom: number; pitch: number; dx: number; dy: number; pins: boolean };
export type RoomTrace = { day: number; minute: number; sheets: number; sealed: boolean };
export type Scene = { selection(key: string): void; update(trace: RoomTrace | null): void; dispose(): void };
export function mountScene(root: HTMLElement, options: {
  owner: boolean;
  embedded?: boolean;
  camera: RefObject<Camera | null>;
  open(key: ObjectKey, x: number, y: number): void;
  select(key: ObjectKey): void;
}): Scene;
