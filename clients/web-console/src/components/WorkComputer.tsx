import { formats } from '../computerUse';
import type { ComputerTarget } from '../work';

export function fieldTitle(job: ComputerTarget & { name?: string; revision?: number }) {
  const type = job.check === 'artifact' && job.format ? `导出 ${formats[job.format]}`
    : job.mode === 'read' ? '只读查看' : job.check ? '操作电脑' : '编辑区';
  return `${type} · ${job.name} · 授权第 ${job.revision} 版`;
}

export function CommissionNote({ target }: { target: ComputerTarget }) {
  return <small>
    {target.mode === 'read' ? '只读查看所选范围。' : '只能在你选择的范围内操作。'}
    {target.check === 'artifact' && target.format
      ? `本机核对原件与 ${formats[target.format]} 导出版本，你再验收具体内容。`
      : '完成后由你在本机验收。'}
    委托目标需你单独批准。交付约定只发送另行核对的文字，不发送文件。
  </small>;
}

export function CommissionPreview({ args, repeat }: {
  args: Record<string, unknown>; repeat: boolean;
}) {
  const format = args.format;
  const output = format === 'png' || format === 'json' || format === 'text' ? formats[format] : '';
  return <>
    <p>授权第 {String(args.revision)} 版 · {args.mode === 'read'
      ? '只读查看' : args.confirm_input ? '每次输入前需你确认' : '可连续操作'}</p>
    <pre>{String(args.goal)}</pre>
    <small>目标和可见控件文字交给 {String(args.action_model)}。
      {!!args.vision_model && <>图像、目标和控件也可交给 {String(args.vision_model)}。</>}
      {output ? `本机核对原件和 ${output} 文件后，由你验收导出版本。` : '请在本机验收结果。'}
      {typeof args.base === 'number' && <>验收后将明文保存在本机版本库，起点 v{args.base}。</>}
      {repeat && '这个范围此前有过验收记录，请核对本次目标后再决定是否委托。'}</small>
  </>;
}
