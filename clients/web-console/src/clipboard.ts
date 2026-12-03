/** The caller supplies display-safe text. Never read the user's clipboard or change their selection. */
export async function copyPlainText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // A secure context can expose the API but refuse the write.
  }

  // LAN HTTP: handle the synchronous browser copy event instead of focusing a temporary input.
  let supplied = false;
  const onCopy = (event: ClipboardEvent) => {
    event.preventDefault();
    if (!event.clipboardData) return;
    event.clipboardData.setData('text/plain', text);
    supplied = true;
  };
  document.addEventListener('copy', onCopy, true);
  try {
    return document.execCommand('copy') && supplied;
  } catch {
    return false;
  } finally {
    document.removeEventListener('copy', onCopy, true);
  }
}
