import { useEffect, useSyncExternalStore } from 'react';
import { api } from './api';

const FALLBACK = '她';

let current = FALLBACK;
let started = false;
const listeners = new Set<() => void>();

function publish(name: string): void {
  current = name;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function loadPersonaName(): void {
  api
    .persona()
    .then((persona) => {
      const name = (persona.display_name || persona.name || '').trim();
      if (name) publish(name);
    })
    .catch(() => {
      // Keep fallback pronoun on failure.
    });
}

export function invalidatePersonaName(): void {
  started = false;
  if (typeof window !== 'undefined') {
    loadPersonaName();
    started = true;
  }
}

export function usePersonaName(): string {
  useEffect(() => {
    if (started) return;
    started = true;
    loadPersonaName();
  }, []);
  return useSyncExternalStore(subscribe, () => current);
}
