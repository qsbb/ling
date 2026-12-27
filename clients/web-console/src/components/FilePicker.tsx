import type { ComponentPropsWithoutRef } from 'react';
import { AttachIcon } from './Icons';

type FilePickerProps = Pick<ComponentPropsWithoutRef<'input'>, 'accept' | 'disabled' | 'aria-describedby' | 'id'> & {
  label: string;
  onPick: (file: File) => void;
};

/** 单文件选择保留原生键盘与触屏入口。文件名和上传回执由调用方根据实际状态显示。 */
export function FilePicker({ label, onPick, ...props }: FilePickerProps) {
  return (
    <label className="button file-picker">
      <AttachIcon />{label}
      <input type="file" aria-label={label} {...props} onChange={event => {
        const file = event.currentTarget.files?.[0];
        // 允许上传失败或移除文件后再次选择同一份。
        event.currentTarget.value = '';
        if (file) onPick(file);
      }} />
    </label>
  );
}
