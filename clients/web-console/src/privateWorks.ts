// Announce a possible change of permission, never the source, its text or an id.
const event = 'ling:private-works-changed';

function updates() {
  try { return new BroadcastChannel(event); }
  catch { return undefined; }
}

export function privateSourcesChanged() {
  window.dispatchEvent(new Event(event));
  const channel = updates();
  channel?.postMessage(null);
  channel?.close();
}

export function watchPrivateSources(refresh: () => void) {
  const channel = updates();
  if (channel) channel.onmessage = refresh;
  else window.addEventListener(event, refresh);
  return () => {
    channel?.close();
    window.removeEventListener(event, refresh);
  };
}
