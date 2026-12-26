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

// Keep the last selection when pressing a button collapses it. Never take text
// from the invitation, surrounding controls, another manuscript or a chat.
export function watchManuscriptSelection(body: HTMLPreElement, select: (text: string) => void) {
  function remember() {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed) return;
    const range = selection.rangeCount === 1 ? selection.getRangeAt(0) : undefined;
    const text = range && body.contains(range.commonAncestorContainer) ? range.toString() : '';
    select(text.trim() ? text : '');
  }
  document.addEventListener('selectionchange', remember);
  return () => document.removeEventListener('selectionchange', remember);
}
