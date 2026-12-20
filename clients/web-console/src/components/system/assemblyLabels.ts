import { roleMeta } from '../model-settings/shared';

// Only render known diagnostic labels. Future codes, raw causes and settings stay out of the UI.
export function label(names: Record<string, string>, code: unknown, fallback = '未知'): string {
  return typeof code === 'string' && Object.hasOwn(names, code) ? names[code]! : fallback;
}

const topics = {
  'activity.intent.consider': '考虑下一项活动', 'activity.intent.step': '推进活动',
  'activity.notice.recognize': '查看活动结果', 'attention.tick': '分配注意力',
  'commitment.dispatch': '履行约定', 'deferred.reply.sweep': '检查延后回复',
  'delivery.reconcile': '核对投递', 'desktop.activity.decide': '桌面活动判断',
  'dream.generate': '生成梦境', 'embedding.backfill': '补齐记忆向量', 'intent.tick': '检查意图',
  'life.bedtime': '睡前安排', 'life.plan': '生活规划', 'life.schedule': '日程安排', 'life.tick': '推进生活',
  'livestream.decide': '直播决策', 'livestream.speech': '直播发言', 'living.project': '更新生活状态',
  'media.describe': '描述媒体', 'media.read.cleanup': '清理媒体读取记录', 'media.sticker.tag': '标注表情',
  'media.video.read': '读取视频', 'memory.archive': '归档记忆', 'memory.consolidate': '整理记忆',
  'memory.extract': '提炼记忆', 'memory.gist.refresh': '更新记忆摘要', 'memory.group_jargon': '整理群内用语',
  'memory.purge': '清除记忆', 'memory.purge.sweep': '检查记忆清除进度', 'memory.shared_arrangement': '整理群内约定',
  'plugin.turn.completed': '通知插件轮次结束', 'private_practice.run': '独立练习',
  'proactive.collect': '收集主动联系线索', 'proactive.dispatch': '发出主动联系',
  'proactive.draft': '起草主动联系', 'proactive.scheduled': '定时联系',
  'qq.action.check_claim': '核对 QQ 操作', 'qq.action.observed': '观察 QQ 操作', 'qq.action.reserved': '预留 QQ 操作',
  'reflection.review': '回顾对话', 'relationship.update': '更新关系',
  'schedule.observation-replan': '按观察调整日程', 'schedule.outline': '生成日程概要',
  'schedule.refine': '细化日程', 'schedule.replan': '重新规划日程', 'schedule.seam': '衔接日程',
  'self.timeline': '更新个人时间线', 'session.purge': '清理会话', 'sleep.settle': '睡眠结算',
  'window.summary': '生成窗口摘要', 'work.notice.recognize': '查看事项结果', 'work.video.read': '读取事项视频',
};
const tools = {
  'clock.now': '查看时间', 'knowledge.search': '查阅本地资料', 'web.search': '查找公开资料',
  'media.watch_video': '观看视频', 'memory.experience': '核对原话', 'memory.shared_arrangement': '查看本群约定',
  memory_current_fact: '核对近况', memory_source: '查阅记忆来源', 'message.recall': '撤回消息',
  'diagnostics.echo': '回显测试', 'shell.readonly': '只读命令',
};
const platforms = {
  onebot: 'QQ · OneBot', qqbot: 'QQ 官方机器人', web: '网页对话', access: '接入控制',
  embodiment: '具身交谈', bilibili: '哔哩哔哩', wechat: '微信', custom_http: '自定义直播',
  stage: '舞台', desktop: '桌面',
};
const reserved = {
  'dialogue.deep': '深度对话', 'realtime.voice': '实时语音', planning: '规划', 'moderation.advisory': '审核建议',
};

export const topicName = (id: string) => label(topics, id, '未识别的任务');
export const toolName = (id: string) => label(tools, id, '未识别的工具');
export const platformName = (id: string) => label(platforms, id, '其他平台');
export function modelName(id: string) {
  const role = roleMeta(id);
  return role?.distributionLabel ?? role?.label ?? label(reserved, id, '未识别的职责');
}
