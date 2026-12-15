// @vitest-environment jsdom
/**
 * OneBot 的 QQ Phase 1/2 配置：「群聊互动与消息解析」「表情包自动采集」两组。
 *
 * 字段键与默认值抄自 `src/ling/settings/connector_fields.py`（固件里的 8 项）。
 * 这里保护四件事：
 * 1. 8 个键**都**在各自分组里，且不再藏在「高级设置」折叠里（正向 + 负向成对）；
 * 2. 采集模式是三档下拉、数字项是带下限的数字框——后端只给 `control: "text"`；
 * 3. 总开关在草稿里关掉时，子项标「暂不生效」，开着时不标（两种状态各一条）；
 * 4. 改动仍按原有规则只发改过的键（下拉 / 数字清空走 `clear`）。
 *
 * 用 `renderToStaticMarkup` 再交给 DOMParser：只看"画了什么"，不跑实例面板的请求。
 */
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  ONEBOT_INTERACTION_KEYS,
  ONEBOT_STICKER_COLLECT_KEYS,
  buildConnectorChange,
  draftFromFields,
  inactiveFieldNote,
  type FieldDraft,
} from './components/ConnectorsPage';
import { FIELD_IDS_FOR_TESTS, makeConnector, onebotFields, renderConnectorCard } from './connectors.fixtures.test-helpers';
import type { ConnectorField } from './types';

function renderDom(fields: ConnectorField[] = onebotFields(), draft?: Record<string, FieldDraft>): Document {
  const connector = makeConnector({ fields });
  const markup = renderToStaticMarkup(renderConnectorCard(connector, draft ? { draft } : {}));
  return new DOMParser().parseFromString(`<!doctype html><body>${markup}</body>`, 'text/html');
}

function inputIn(root: ParentNode, key: string): HTMLElement | null {
  return root.querySelector(`[data-testid="connector-input-${key}"]`);
}

function withField(key: string, patch: Partial<ConnectorField>): ConnectorField[] {
  return onebotFields().map((field) => (field.key === key ? { ...field, ...patch } : field));
}

describe('分组：8 个新键各归其位', () => {
  it('旧版 OneBot 的 21 项字段仍包含全部 8 项互动与采集配置', () => {
    expect(FIELD_IDS_FOR_TESTS.onebot).toHaveLength(21);
    for (const key of [...ONEBOT_INTERACTION_KEYS, ...ONEBOT_STICKER_COLLECT_KEYS]) {
      expect(FIELD_IDS_FOR_TESTS.onebot).toContain(key);
    }
  });

  it('群聊互动组含转发解析 / 展开条数 / 贴表情 / 围观互戳，表情采集组含另外四项', () => {
    const doc = renderDom();
    const interaction = doc.querySelector('[data-testid="onebot-group-interaction"]');
    const sticker = doc.querySelector('[data-testid="onebot-group-sticker-collect"]');
    expect(interaction?.querySelector('h4')?.textContent).toBe('群聊互动与消息解析');
    expect(sticker?.querySelector('h4')?.textContent).toBe('表情包自动采集');
    for (const key of ONEBOT_INTERACTION_KEYS) {
      expect(inputIn(interaction!, key), key).not.toBeNull();
      expect(inputIn(sticker!, key), key).toBeNull();
    }
    for (const key of ONEBOT_STICKER_COLLECT_KEYS) {
      expect(inputIn(sticker!, key), key).not.toBeNull();
      expect(inputIn(interaction!, key), key).toBeNull();
    }
  });

  it('新键不在「高级设置」折叠里，原有的高级项还在', () => {
    const doc = renderDom();
    const advanced = doc.querySelector('[data-testid="onebot-group-advanced"]')!;
    expect(advanced).not.toBeNull();
    expect(inputIn(advanced, 'LING_ONEBOT_MEDIA_HOSTS')).not.toBeNull();
    for (const key of [...ONEBOT_INTERACTION_KEYS, ...ONEBOT_STICKER_COLLECT_KEYS]) {
      expect(inputIn(advanced, key), key).toBeNull();
      // 每个键只画一次：既不丢，也不在两处各画一个。
      expect(doc.querySelectorAll(`[data-testid="connector-input-${key}"]`), key).toHaveLength(1);
    }
  });

  it('字段名用界面文案，原注册表名留在悬停提示里', () => {
    const doc = renderDom();
    const nameOf = (key: string) =>
      doc.querySelector(`[data-testid="connector-field-${key}"] .connector-field__name`);
    expect(nameOf('LING_ONEBOT_FORWARD_PARSE_ENABLED')?.textContent).toBe('合并转发解析');
    expect(nameOf('LING_ONEBOT_FORWARD_MAX_NODES')?.textContent).toBe('最多展开条数');
    expect(nameOf('LING_ONEBOT_EMOJI_LIKE_ENABLED')?.textContent).toBe('主动贴表情');
    expect(nameOf('LING_ONEBOT_POKE_BYSTANDER_ENABLED')?.textContent).toBe('围观互戳');
    expect(nameOf('LING_ONEBOT_STICKER_COLLECT_MODE')?.textContent).toBe('采集模式');
    expect(nameOf('LING_ONEBOT_STICKER_MIN_SEEN')?.textContent).toBe('触发次数阈值');
    expect(nameOf('LING_ONEBOT_STICKER_DAILY_QUOTA')?.textContent).toBe('每日最大打标配额');
    expect(nameOf('LING_ONEBOT_STICKER_GROUP_WHITELIST')?.textContent).toBe('群白名单');
    expect(nameOf('LING_ONEBOT_STICKER_COLLECT_MODE')?.getAttribute('title')).toContain('LING_ONEBOT_STICKER_COLLECT_MODE');
    // 没有预设的老字段照旧用后端 label。
    expect(nameOf('LING_ONEBOT_MEDIA_HOSTS')?.textContent).toBe('说明');
  });
});

describe('控件形态', () => {
  it('采集模式是三档下拉，选中当前值；默认来源时不给「清除覆盖」', () => {
    const select = inputIn(renderDom(), 'LING_ONEBOT_STICKER_COLLECT_MODE') as HTMLSelectElement;
    expect(select.tagName).toBe('SELECT');
    expect([...select.options].map((option) => option.textContent)).toEqual(['关闭', '进入待审池', '自动入库']);
    expect([...select.options].map((option) => option.value)).toEqual(['off', 'review', 'auto']);
    expect(select.querySelector('option[selected]')?.getAttribute('value')).toBe('review');
  });

  it('网页上存过覆盖时多一项「清除覆盖（回退默认：进入待审池）」', () => {
    const fields = withField('LING_ONEBOT_STICKER_COLLECT_MODE', { value: 'auto', source: 'db' });
    const select = inputIn(renderDom(fields), 'LING_ONEBOT_STICKER_COLLECT_MODE') as HTMLSelectElement;
    const clear = [...select.options].find((option) => option.value === '');
    expect(clear?.textContent).toBe('清除覆盖（回退默认：进入待审池）');
    expect(select.querySelector('option[selected]')?.getAttribute('value')).toBe('auto');
  });

  it('环境变量里的无效值如实列出，不显示成第一项', () => {
    const fields = withField('LING_ONEBOT_STICKER_COLLECT_MODE', { value: 'sometimes' });
    const select = inputIn(renderDom(fields), 'LING_ONEBOT_STICKER_COLLECT_MODE') as HTMLSelectElement;
    expect(select.querySelector('option[selected]')?.textContent).toBe('当前值 sometimes（无效）');
  });

  it('三个数字项是 number 输入框，下限与后端校验一致（配额可以是 0）', () => {
    const doc = renderDom();
    const maxNodes = inputIn(doc, 'LING_ONEBOT_FORWARD_MAX_NODES') as HTMLInputElement;
    const minSeen = inputIn(doc, 'LING_ONEBOT_STICKER_MIN_SEEN') as HTMLInputElement;
    const quota = inputIn(doc, 'LING_ONEBOT_STICKER_DAILY_QUOTA') as HTMLInputElement;
    expect([maxNodes.type, minSeen.type, quota.type]).toEqual(['number', 'number', 'number']);
    expect(maxNodes.getAttribute('min')).toBe('1');
    expect(maxNodes.getAttribute('max')).toBe('999');
    expect(minSeen.getAttribute('min')).toBe('1');
    expect(quota.getAttribute('min')).toBe('0');
    expect(maxNodes.value).toBe('20');
    expect(quota.parentElement?.textContent).toContain('张 / 天');
  });

  it('群白名单是 textarea，占位符说清"留空 = 不采集"', () => {
    const whitelist = inputIn(renderDom(), 'LING_ONEBOT_STICKER_GROUP_WHITELIST') as HTMLTextAreaElement;
    expect(whitelist.tagName).toBe('TEXTAREA');
    expect(whitelist.getAttribute('placeholder')).toBe('每行一个群号。留空 = 不在任何群采集');
    // 其他名单项的占位符不受影响。
    const hosts = inputIn(renderDom(), 'LING_ONEBOT_MEDIA_HOSTS') as HTMLTextAreaElement;
    expect(hosts.getAttribute('placeholder')).toContain('回退到默认');
  });
});

describe('依赖总开关：草稿里关掉才标「暂不生效」', () => {
  it('默认草稿（转发解析开、模式 review）没有任何一项被标', () => {
    const doc = renderDom();
    expect(doc.querySelectorAll('[data-inactive="true"]')).toHaveLength(0);
  });

  it('转发解析关掉：只有「最多展开条数」被标', () => {
    const fields = onebotFields();
    const draft = { ...draftFromFields(fields), LING_ONEBOT_FORWARD_PARSE_ENABLED: { kind: 'switch', value: false } } as Record<string, FieldDraft>;
    const doc = renderDom(fields, draft);
    const inactive = [...doc.querySelectorAll('[data-inactive="true"]')].map((node) => node.getAttribute('data-testid'));
    expect(inactive).toEqual(['connector-field-LING_ONEBOT_FORWARD_MAX_NODES']);
    expect(doc.querySelector('[data-testid="connector-hint-LING_ONEBOT_FORWARD_MAX_NODES"]')?.textContent)
      .toBe('合并转发解析已关闭，此项暂不生效');
    // 不禁用：可以先调好数值再打开总开关。
    expect((inputIn(doc, 'LING_ONEBOT_FORWARD_MAX_NODES') as HTMLInputElement).disabled).toBe(false);
  });

  it('采集模式改成 off：阈值 / 配额 / 白名单被标，模式本身不标', () => {
    const fields = onebotFields();
    const draft = { ...draftFromFields(fields), LING_ONEBOT_STICKER_COLLECT_MODE: { kind: 'text', value: 'off' } } as Record<string, FieldDraft>;
    const doc = renderDom(fields, draft);
    const inactive = [...doc.querySelectorAll('[data-inactive="true"]')].map((node) => node.getAttribute('data-testid'));
    expect(inactive).toEqual([
      'connector-field-LING_ONEBOT_STICKER_MIN_SEEN',
      'connector-field-LING_ONEBOT_STICKER_DAILY_QUOTA',
      'connector-field-LING_ONEBOT_STICKER_GROUP_WHITELIST',
    ]);
  });

  it('inactiveFieldNote 只看草稿值：auto 与 review 都不算关', () => {
    const base = draftFromFields(onebotFields());
    for (const mode of ['review', 'auto']) {
      const draft = { ...base, LING_ONEBOT_STICKER_COLLECT_MODE: { kind: 'text', value: mode } } as Record<string, FieldDraft>;
      expect(inactiveFieldNote('LING_ONEBOT_STICKER_MIN_SEEN', draft), mode).toBeNull();
    }
    const off = { ...base, LING_ONEBOT_STICKER_COLLECT_MODE: { kind: 'text', value: 'off' } } as Record<string, FieldDraft>;
    expect(inactiveFieldNote('LING_ONEBOT_STICKER_MIN_SEEN', off)).toBe('采集模式已关闭，此项暂不生效');
    expect(inactiveFieldNote('LING_ONEBOT_STICKER_COLLECT_MODE', off)).toBeNull();
    expect(inactiveFieldNote('LING_ONEBOT_MEDIA_HOSTS', off)).toBeNull();
  });
});

describe('变更请求体：新字段沿用"只发改过的键"', () => {
  it('模式改 auto、阈值改 3、加白名单群 → 三个 set，别的键不出现', () => {
    const fields = onebotFields();
    const draft: Record<string, FieldDraft> = {
      ...draftFromFields(fields),
      LING_ONEBOT_STICKER_COLLECT_MODE: { kind: 'text', value: 'auto' },
      LING_ONEBOT_STICKER_MIN_SEEN: { kind: 'text', value: '3' },
      LING_ONEBOT_STICKER_GROUP_WHITELIST: { kind: 'list', items: ['100200300', ' 0012345 ', ''] },
    };
    const { change, dirty } = buildConnectorChange(fields, draft);
    expect(dirty).toBe(true);
    expect(change.set).toEqual({
      LING_ONEBOT_STICKER_COLLECT_MODE: 'auto',
      LING_ONEBOT_STICKER_MIN_SEEN: '3',
      // 群号保持字符串（前导零不丢）。
      LING_ONEBOT_STICKER_GROUP_WHITELIST: ['100200300', '0012345'],
    });
    expect(change.clear).toEqual([]);
  });

  it('清空数字框 / 选「清除覆盖」→ 走 clear，不写空串', () => {
    const fields = withField('LING_ONEBOT_STICKER_COLLECT_MODE', { value: 'auto', source: 'db' });
    const draft: Record<string, FieldDraft> = {
      ...draftFromFields(fields),
      LING_ONEBOT_STICKER_DAILY_QUOTA: { kind: 'text', value: '' },
      LING_ONEBOT_STICKER_COLLECT_MODE: { kind: 'text', value: '' },
    };
    const { change } = buildConnectorChange(fields, draft);
    expect(change.set).toEqual({});
    expect([...change.clear].sort()).toEqual(['LING_ONEBOT_STICKER_COLLECT_MODE', 'LING_ONEBOT_STICKER_DAILY_QUOTA']);
  });

  it('关掉主动贴表情 → 发布尔 false', () => {
    const fields = onebotFields();
    const draft = { ...draftFromFields(fields), LING_ONEBOT_EMOJI_LIKE_ENABLED: { kind: 'switch', value: false } } as Record<string, FieldDraft>;
    expect(buildConnectorChange(fields, draft).change.set).toEqual({ LING_ONEBOT_EMOJI_LIKE_ENABLED: false });
  });
});
