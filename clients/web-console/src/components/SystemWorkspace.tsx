import type { UserInfo } from '../types';
import { useLocationHref } from '../route';
import { Events } from './system/Events';
import { Checks, Overview, Tasks } from './system/Maintenance';
import { ModelCalls } from './system/ModelCalls';
import { Messages } from './system/Messages';
import { Performance } from './system/Performance';
import { eventsPath, Header, Link, messagesPath, performancePath } from './system/common';
import '../system-workspace.css';

export type SystemView = 'overview' | 'messages' | 'performance' | 'events' | 'checks' | 'tasks';

export function SystemWorkspace({ user, view }: { user: UserInfo; view: SystemView }) {
  const href = useLocationHref();
  const params = new URLSearchParams(href.split('?')[1]);
  const owner = user.role === 'owner';
  const canRead = owner || user.role === 'admin';
  const key = JSON.stringify([user.id, user.subject_id, user.role, view, href]);
  function content() {
    if (!canRead || (!owner && (view === 'checks' || view === 'tasks'))) {
      return <p role="alert">{canRead ? '只有所有者可以查看系统维护。' : '只有所有者或管理员可以查看诊断记录。'}</p>;
    }
    switch (view) {
      case 'overview': return owner ? <Overview issue={params.get('issue') ?? ''} /> : <>
        <Header title="诊断总览" />
        <section className="panel sys-detail">
          <div className="sys-actions">
            <Link to={messagesPath}>消息排查 →</Link>
            <Link to={performancePath}>回复性能 →</Link>
            <Link to={eventsPath}>事件日志 →</Link>
          </div>
          <small>系统检查和待处理问题仅所有者可见。</small>
        </section>
      </>;
      case 'checks': return <Checks />;
      case 'tasks': return <Tasks id={params.get('task') ?? ''} update={params.get('update') ?? ''} />;
      case 'messages': return params.get('models') === '1' ? <ModelCalls params={params} /> : <Messages onebot={params.get('onebot') ?? ''} entry={params.get('entry') ?? ''} messageId={params.get('message_id') ?? ''} />;
      case 'performance': return <Performance turn={params.get('turn_id') ?? ''} />;
      case 'events': return <Events params={params} />;
    }
  }
  return <section key={key} className="page system-workspace" data-view={view}>{content()}</section>;
}
