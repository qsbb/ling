import type {
  ImageUpdateProgressV2,
  ImageUpdateTaskV2,
  ImageUpdateUpdaterDetailsV2,
} from '../../types';
import {
  formatImageBytes,
  IMAGE_LAYER_LABELS,
  IMAGE_PULL_QUIET_MS,
  IMAGE_SUBSTEP_LABELS,
  imageProgressAge,
  imageProgressAgeText,
  imageTaskElapsedText,
} from '../../about/image';

export function ImageTaskProgress({
  progress,
  updater,
  task,
  nowMs,
  reconnecting,
}: {
  progress: ImageUpdateProgressV2;
  updater: ImageUpdateUpdaterDetailsV2;
  task: ImageUpdateTaskV2;
  nowMs: number;
  reconnecting: boolean;
}) {
  const running = task.state === 'running';
  const stale = running && (reconnecting || updater.online === false);
  const pulling = progress.step === 'pull_prefetch' || progress.step === 'pull_official';
  const lastProgressAge = imageProgressAge(progress.last_progress_at, nowMs);
  const ageWithoutProgress = lastProgressAge ?? imageProgressAge(progress.started_at, nowMs);
  const quiet =
    running &&
    !stale &&
    pulling &&
    updater.online === true &&
    ageWithoutProgress !== null &&
    ageWithoutProgress >= IMAGE_PULL_QUIET_MS;
  const heartbeat = imageProgressAgeText(imageProgressAge(updater.updated_at, nowMs));
  const lastProgress = imageProgressAgeText(lastProgressAge);
  const elapsed = imageTaskElapsedText(progress.started_at, task.finished_at, task.state, nowMs);
  const download = progress.download;
  const layer = download?.active_layer;
  const current = layer?.state === 'downloading' ? layer.current_bytes : null;
  const total = layer?.state === 'downloading' ? layer.total_bytes : null;
  const percent =
    current != null && total != null && total > 0 ? Math.floor((current / total) * 100) : null;

  return (
    <div className="update-operation" data-testid="image-update-operation">
      <p className="update-operation__row">
        <strong>
          {stale || task.state !== 'running' ? '上次记录 · ' : ''}
          {IMAGE_SUBSTEP_LABELS[progress.step]}
        </strong>
        {elapsed && !stale ? <span>本步骤{elapsed}</span> : null}
      </p>
      {stale ? (
        <p className="update-progress__note">更新器状态已过期，暂时无法确认任务是否仍在运行。</p>
      ) : quiet ? (
        <p className="update-progress__note" data-testid="image-update-pull-quiet">
          久无新进展，仍在等待 Docker。
        </p>
      ) : null}
      {layer != null && running && !stale ? (
        <>
          <p className="update-operation__row">
            <span>
              第 {layer.number} 层 · {IMAGE_LAYER_LABELS[layer.state]}
            </span>
            {current != null ? (
              <span data-testid="image-update-pull-bytes">
                {formatImageBytes(current)}
                {total != null ? ` / ${formatImageBytes(total)}` : ''}
                {percent !== null ? ` · ${percent}%` : ''}
              </span>
            ) : null}
          </p>
          {percent !== null && current != null && total != null ? (
            <progress
              className="update-operation__meter"
              aria-label="当前镜像层下载进度"
              value={current}
              max={total}
            />
          ) : null}
        </>
      ) : null}
      {pulling && running && !stale ? (
        <p className="update-progress__note">
          {download
            ? `Docker 已报告 ${download.observed_layers} 层 · 已处理 ${download.completed_layers} 层 · 缓存 ${download.cached_layers} 层`
            : '等待 Docker 上报镜像层进度。'}
        </p>
      ) : null}
      {running ? (
        <p className="update-progress__note">
          {heartbeat ? `更新器心跳 · ${heartbeat}` : '更新器心跳未知'}
          {'　'}
          {lastProgress ? `最后进展 · ${lastProgress}` : '本步骤暂无进展记录'}
        </p>
      ) : null}
    </div>
  );
}
