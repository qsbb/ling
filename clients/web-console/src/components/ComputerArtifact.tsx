import { formats, type ArtifactView } from '../computerUse';

const originals = { pending: '待检查', same: '与起始版本相同', changed: '已变化', unavailable: '暂时无法核对' };
const outputs = {
  pending: '待检查', missing: '尚未生成', occupied: '位置已占用', unavailable: '暂时无法读取',
  incomplete: '为空或格式不完整', limit: '超出核对范围', removed: '已移走', ready: '可读',
};
const regions = {
  matches: '原尺寸，像素变化仅在指定区域内', unchanged: '区域内未见变化',
  outside: '区域外有变化', resized: '尺寸已改变', unsupported: '无法核对',
};
const reviews = { pending: '未验收', waiting: '请在本机查看', rechecking: '正复核同一版本', accepted: '已验收并复核' };

export function ComputerArtifact({ result }: { result: ArtifactView }) {
  return <dl className="cu-artifact" aria-label="最近一次核对">
    <div><dt>原件</dt><dd>{originals[result.original]}</dd></div>
    <div><dt>{formats[result.format]} 导出</dt>
      <dd>{result.output === 'ready' && `第 ${result.version} 版 · `}{outputs[result.output]}</dd></div>
    {result.region && <div><dt>改动区域</dt><dd>{regions[result.region]}</dd></div>}
    <div><dt>内容</dt><dd>{reviews[result.review]}</dd></div>
    {result.saved && <div><dt>本机版本库</dt>
      <dd>已存 v{result.saved.number} · 起点 v{result.saved.base}
        {result.saved.separate && ' · 另存，保留了原有进度'}</dd></div>}
  </dl>;
}
