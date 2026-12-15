import type { ImageDownloadSource, ImageUpdateUpdaterDetailsV2 } from '../../types';
import {
  IMAGE_DOWNLOAD_SOURCES,
  IMAGE_DOWNLOAD_SOURCE_LABELS,
  imageDownloadSourceSupported,
} from '../../about/image';
import { ChevronIcon } from '../Icons';

// Only public hosts from the updater's built-in routes. Custom registry addresses stay server-side.
const SOURCE_HINTS = {
  direct: 'ghcr.io',
  gh_proxy: 'gh-proxy.com',
  gh_proxy_hk: 'hk.gh-proxy.com',
  gh_proxy_edgeone: 'edgeone.gh-proxy.com',
  mirror: '由部署配置提供',
};

function unavailableHint(updater: ImageUpdateUpdaterDetailsV2, source: ImageDownloadSource) {
  if (updater.online !== true) return updater.online === false ? '更新器离线' : '更新器状态未知';
  if (source === 'mirror') {
    if (updater.mirror_available === false) return '自定义仓库未配置或配置格式有误';
    if (updater.mirror_available == null) return '更新器未报告自定义仓库配置状态';
  }
  return Array.isArray(updater.download_sources) ? '更新器不支持' : '未报告支持';
}

export function DownloadOptions({ updater, selected, previous, submitting, onSelect }: {
  updater: ImageUpdateUpdaterDetailsV2;
  selected: ImageDownloadSource;
  previous?: string | null;
  submitting: boolean;
  onSelect?: (source: ImageDownloadSource) => void;
}) {
  return (
    <details className="update-download-options">
      <summary>
        下载方式
        <strong>{IMAGE_DOWNLOAD_SOURCE_LABELS[selected]}</strong>
        <ChevronIcon size={18} />
      </summary>
      <fieldset className="update-download-source" aria-label="下载方式" disabled={submitting}>
        {IMAGE_DOWNLOAD_SOURCES.map((source) => {
          const supported = imageDownloadSourceSupported(updater, source);
          return (
            <label key={source}>
              <input
                type="radio"
                name="image-download-source"
                value={source}
                checked={selected === source}
                onChange={() => onSelect?.(source)}
                disabled={!supported}
                aria-label={IMAGE_DOWNLOAD_SOURCE_LABELS[source]}
                aria-describedby={`source-hint-${source}`}
              />
              <span>{IMAGE_DOWNLOAD_SOURCE_LABELS[source]}</span>
              <small id={`source-hint-${source}`}>
                {supported ? <>{previous === source && '上次使用 · '}{SOURCE_HINTS[source]}</>
                  : unavailableHint(updater, source)}
              </small>
            </label>
          );
        })}
      </fieldset>
      <div className="update-download-note" aria-live="polite">
        {updater.online !== true ? '更新器在线后才能确认加速线路。'
          : !Array.isArray(updater.download_sources) && selected === 'direct'
            ? '当前更新器未声明内置线路能力。'
            : selected === 'direct'
              ? '直接从 GHCR 下载镜像。下载较慢时可尝试加速线路。'
              : '加速仓库仅预取镜像层，仍需连接 GHCR 核验版本和镜像身份。'}
        {' '}线路连通性尚未检测。
      </div>
    </details>
  );
}
