import { useState } from 'react';
import { ExtensionsIcon } from './Icons';
import { PolicyForm, type PolicyField } from './PolicyForm';
import { PersonaFeed } from './persona/PersonaFeed';
import { ToolStatus } from './ToolStatus';

const TOOL_FIELDS: PolicyField[] = [
  {
    key: 'tools_enabled',
    label: '允许对话调用工具',
    hint: '对所有人设生效。需绑定支持工具调用的模型，具体可用范围由会话授权决定。',
    kind: 'bool',
  },
  {
    key: 'browser_search_enabled',
    label: '允许浏览公开网页',
    hint: '非密封私聊中可将当前消息里的搜索词提交给必应并读取公开网页，无需 Brave 密钥。',
    kind: 'bool',
  },
  {
    key: 'bilibili_search_enabled',
    label: '允许搜索 B 站视频',
    hint: '非密封私聊中可用当前消息里的搜索词查找公开视频，不使用你的登录账号。',
    kind: 'bool',
  },
];

export function CapabilitiesPanel({ onBack }: { onBack: () => void }) {
  const [revision, setRevision] = useState(0);

  return (
    <div className="tool-capabilities">
      <PolicyForm
        title="通用能力"
        hint=""
        fields={[{ title: '工具权限', icon: <ExtensionsIcon />, fields: TOOL_FIELDS }]}
        section="dialogue"
        embedded
        onBack={onBack}
        onPublished={() => setRevision(value => value + 1)}
      />
      <div className="tool-capabilities__extras">
        <ToolStatus canGrant revision={revision} />
        <PersonaFeed />
      </div>
    </div>
  );
}
