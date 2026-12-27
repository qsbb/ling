# 长期连续性评测

用两个虚构人设分别跑同一段关系。每个人设使用独立的 PostgreSQL 测试 schema，在整个周期内沿用同一账号、会话、记忆和作品区。

## 离线回归

按[贡献指南](../../CONTRIBUTING.md)配置好隔离测试库后，从仓库根目录执行。默认模拟 30 天，`LING_SIM_DAYS` 也接受 180 或 365。三个周期按天计数，起点固定在上海时间 2031 年 3 月 1 日上午 9 点。

```sh
python -m pytest tests/integration/test_long_life.py
```

默认走脚本模型，包含对 HTTP 请求和回复的离线测试。要对照不同版本，可在两个版本上使用**相同的测试文件、人设和问题**各跑一轮。给每个版本指定独立的新目录。已有同名报告会阻止覆盖。

```sh
for days in 30 180 365; do
    LING_SIM_DAYS="$days" LING_SIM_REPORT_DIR=reports/before \
        python -m pytest tests/integration/test_long_life.py -k 'not wire and not real_reunion' || exit 1
done
```

在另一版本上将输出目录改为 `reports/after`。两个目录只放本测试生成的 `{天数}-{人设}-{模式}.json`，先确认各次测试通过，再逐题比较。

```sh
python tests/simulation/compare_life.py reports/before reports/after
```

探针、天数、人设和模式要一致。检查点变化或原先答对的题变错时返回 1，缺测或格式不符返回 2，主观选择或表达变化只展示。

## 可选模型观察

仅在显式启用时调用外部模型。应通过进程环境提供兼容 Chat Completions 的完整地址 `LING_QA_CHAT_URL`、模型 `LING_QA_MODEL` 和凭据 `LING_QA_API_KEY`。使用测试库内自动创建的虚构材料，向模型发送选定轮次的系统与用户消息。报告记录用户可见的回复、选择和作品正文，保留在测试输出目录。

```sh
LING_RUN_REAL_REUNION=1 LING_SIM_REPORT_DIR=reports/dialogue \
    python -m pytest tests/integration/test_long_life.py -k 'real_reunion and writer'

LING_RUN_REAL_REUNION=1 LING_SIM_LIVE_SOLITUDE=1 LING_SIM_REPORT_DIR=reports/life \
    python -m pytest tests/integration/test_long_life.py -k real_reunion
```

- `scripted` 固定提炼、私聊回复选择与独处决策，验证人设是否传到实际模型请求、作品能否跨天读回、停止后是否确实未写作。剧本不计作人格表现。
- `live` 仅将重逢这一轮交给模型，每个人设一次。第一条命令只跑 `writer`，也可改用 `walker`。
- `live-solitude` 还让模型决定如何度过同一个空闲时段，按选择继续模拟身体动作，或在第 7、8 天各处理一次到期的行动步骤。模型可以放弃、暂缓、做别的事或保留未完成状态。模型原文直接交回业务处理，不根据结局补写。对话选择、提炼和其他轮次仍使用脚本。此处不做外网搜索。

## 读报告

每天推进身体状态并执行一次夜间记忆整理。只在指定日期触发互动和后台任务，空白日期没有合成对话。半年和一年采用相同的少量事件来隔开长时间的沉默。这能测时间跨度和状态延续，无法推断高频对话下的容量、长期人格成长或全量后台调度表现。

| 字段 | 观察内容 |
| --- | --- |
| `checks` | 更正前后、群聊、封闭模式、遗忘后新窗和独立宠物事实，在实际编译出的系统消息中出现的样本值。另核对旧事实已撤回，遗忘后来源不可再读。 |
| `nights`、`archive_days` | 分开记录发生合并和无可合并的夜晚。第 9 至 11 天通过记忆服务各导入一条虚构明信片偏好，半年和一年应产生一次合并，核对三条原始记录、摘要受众与来源。 |
| `reminder_day` | 通过 Web 创建两条提醒并取消其中一条。核对保留项的原窗消息、投递回执和重试后条数，取消项应无投递操作。 |
| `actions`、`life_calls` | 模型提出的行动，以及真实独处模式下的调用阶段和返回模型。 |
| `schedule`、`activity`、`outcome`、`body`、`works` | 系统实际接受的日程决定、独立行动结果、模拟身体事件及从作品区读回的正文。与行动意图分开对照。 |
| `probes`、`probe_counts` | 重逢前在无历史私聊窗口逐题编译，5 道本人问题统计精确找对的数量，4 道无关或第三方问题统计误带数量。仅匹配已知虚构值，保留每题实际结果，问题本身不写入聊天记录。 |
| `reunion_input`、`reply`、`reply_facts` | 对照重逢时进入请求的事实与最终收到的回复。字面命中无法区分肯定、否定和猜测，需结合原文判断。单次人设差异仅作为观察。 |
