import { useState } from 'react';
import { PolicyForm, type PolicyField } from './PolicyForm';
import { PersonaFeed } from './persona/PersonaFeed';
import { ToolStatus } from './ToolStatus';

const TOOL_FIELDS: PolicyField[] = [
  {
    key: 'tools_enabled',
    label: '允许对话调用工具',
    hint: '需绑定支持工具调用的模型。非密封私聊可使用已开放的来源，搜索词从当前消息摘取。',
    kind: 'bool',
  },
  {
    key: 'browser_search_enabled',
    label: '允许浏览公开网页',
    hint: '可将查询词提交给必应，并按结果序号读取公开网页正文。无需 Brave 密钥。',
    kind: 'bool',
  },
  {
    key: 'bilibili_search_enabled',
    label: '允许搜索 B 站视频',
    hint: '可将查询词提交给 B 站，查看公开视频标题、作者和简介。不会使用你的登录账号。',
    kind: 'bool',
  },
];

export function CapabilitiesPanel({ onBack }: { onBack: () => void }) {
  const [revision, setRevision] = useState(0);

  return (
    <div className="tool-capabilities">
      <PolicyForm
        title="通用能力"
        hint="这些开关对所有人设生效。工具是否可用还取决于模型、当前会话和授权。"
        fields={TOOL_FIELDS}
        section="dialogue"
        embedded
        onBack={onBack}
        onPublished={() => setRevision(value => value + 1)}
      />
      <ToolStatus canGrant revision={revision} />
      <PersonaFeed />
    </div>
  );
}
