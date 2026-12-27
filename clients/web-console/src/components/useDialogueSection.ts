import { useEffect, useState } from 'react';
import { navigate, useLocationHref } from '../route';
import { dialogueTabFromHref, dialogueTabHref } from '../tabs';

/** 功能搜索和会话设置可以指向具体分区。页签内切换不增加浏览器返回的层数。 */
export function useDialogueSection<const K extends string>(
  tab: 'replies' | 'groups' | 'expressions', keys: readonly [K, ...K[]],
) {
  const href = useLocationHref();
  const params = new URL(href, window.location.href).searchParams;
  const requested = params.get('section') ?? (tab === 'groups' && params.get('account') ? 'accounts' : null);
  const target = dialogueTabFromHref(href) === tab ? keys.find(key => key === requested) : undefined;
  const [last, setLast] = useState(target ?? keys[0]);
  useEffect(() => { if (target) setLast(target); }, [target]);

  function select(next: K) {
    const path = dialogueTabHref(tab);
    navigate(path + (tab === 'replies' ? '?' : '&') + 'section=' + next, { replace: true });
  }
  return [target ?? last, select] as const;
}
