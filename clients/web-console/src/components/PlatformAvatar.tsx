import { useState, type ReactNode } from 'react';
import './platform-avatar.css';

export function PlatformAvatar({ url, fallback }: { url?: string | null; fallback: ReactNode }) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  return url && url !== failedUrl ? (
    <img
      key={url}
      className="platform-avatar__image"
      src={url}
      alt=""
      referrerPolicy="no-referrer"
      loading="lazy"
      onError={() => setFailedUrl(url)}
    />
  ) : fallback;
}
