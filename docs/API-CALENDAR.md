# 月历、班表与课表

这些接口仅供角色所有者使用。所有日期写成 `YYYY-MM-DD`，每份日历单独使用自己的当地日期。读取月历、查看预览都不会生成日程或触发活动。已确认的课节、班次和预约会保护相应时间。实际是否出发、到场、请假或缺席，需要另外的行动记录。

## 读取月历

`GET /v1/life/calendar?month=2030-01` 返回展示时区下的月份。省略 `month` 时读取当前月。

| 字段 | 含义 |
| --- | --- |
| `month`、`display_timezone`、`display_today` | 当月第一天和查看者当地时间信息 |
| `actor_timezone`、`actor_today` | 角色所在时区和今天 |
| `entries` | 本月有交集的意向、预约、每周重复和实际生效的班次、课节 |
| `schedules` | 与当月有关且尚未停用的班表、课表等，含 `id` 和最新 `revision` |
| `adjustments` | 上述日历里涉及当月的有效调整，含 `id` 和 `schedule_id`。跨月调动从两端都能查到 |
| `day_notes` | 以展示日期为键的简短说明。放假、停课等没有占时的变化也可以有说明 |
| `rules`、`skipped` | 旧版每周重复及其已跳过的日期 |
| `plan_states` | 已有日程的状态，待刷新的日期显示为 `pending` |

`entries[].kind` 为 `intent`、`appointment` 或 `weekly`。新班表和课表使用 `weekly` 并带 `schedule_id`。以 `display_dates` 决定展示在哪几天，以带时区的 `start_at`、`end_at` 得到完整时段。结束时刻不计入占时，贴着上一节下课时间开课不会产生冲突。发生重叠时双方都保留并标 `conflict`。弹性意向不占用具体时段。

月历与变更预览还会核对当前登录人在 `/v1/commitments` 下可读的个人约定。发生重叠时，只在已有日历项上标记 `conflict=true`。约定仍在原入口管理，月历不会另列正文、时刻或条数。其他人的约定不影响这个标记或预览令牌。

明确预留时长的约定在提醒送达后仍占用原时段。仅提醒（`duration_minutes=0`）不占时。没有填写时长的旧约定沿用待处理期间的 60 分钟保护。改期、取消或来源撤回后，按仍然可读的有效时段重新判断。跨月夜班按整次起止核对冲突。

班次实例的 `id` 是不透明的来源标识。跨午夜的班次沿用一个标识。半天请假导致中间断开时，各段有独立标识。`slot_id` 指向常规时段，`occurrence_day` 是实际排班的当地开始日，`origin_day` 是原课表或班表日期。可选的 `teaching_week`、`location`、`preparation_minutes`、`adjustment_ids`、`explanation` 说明教学周、地点、提前准备时间和变动依据。准备时间是安排生活时的参考，不证明她已经起床或出发。

## 预览与确认

1. 把操作发到 `POST /v1/life/calendar/schedules/preview`。每次新操作生成一个 UUID 作为 `request_key`。
2. 按返回的 `timezone` 展示 `days[].day`、`before`、`after`。每个日期同时保留独立预约和其他日历的安排，方便核对冲突。跨日调动展示原日和目标日，跨夜还可涉及相邻日期。长区间取前 31 天和边界日期，`truncated=true` 表示仅展示部分日期。
3. 确认后，给原请求加上返回的 `preview_token`，发到 `POST /v1/life/calendar/schedules/apply`。变更与已有日程的局部更新一起提交。收到 `id`、`revision`、`adjustment_id` 和 `replayed` 后，重新读取受影响月份。

| 请求的 `action` | 同时提交的字段 |
| --- | --- |
| `save` 新建 | `schedule` |
| `save` 编辑 | `schedule_id`、`revision`、完整的 `schedule`，保留未删除时段的原始 `slots[].id` |
| `adjust` | `schedule_id`、`revision`、`adjustment` |
| `restore` | `schedule_id`、`revision`、要撤销的 `adjustment_id` |
| `cancel` | `schedule_id`、`revision`，停用整份日历，已过去的安排仍可查 |

修改提交的始终是整份日历的当前版本。确认时内容或版本已经变化会返回 409，重新读月历并预览。请求字段不符或跳过预览会返回 422，无权访问返回 403，找不到日历或调整返回 404。错误说明见 `error.message`。

网络重试沿用原 `request_key` 和请求内容，成功的重复提交返回原回执并标记 `replayed=true`。重复收到同一份通知，可在同一日历内沿用 `adjustment.notice_id`。即使此前已撤销，也只会返回原回执。复用请求号或通知号但更换内容会返回 409。

## 新建课表

下面是第 5 至第 9 教学周的单周实验课，每周日另有练习。日期范围含首尾，时区省略时取角色时区，建好后固定。班表的 `category` 可选 `school`、`work`、`other`，`source` 可选填。

```json
{
  "request_key": "23c99d26-f826-467c-8ff3-9cf10a353053",
  "action": "save",
  "schedule": {
    "title": "春季选修课",
    "category": "school",
    "timezone": "Asia/Shanghai",
    "source": "春季课程通知",
    "date_start": "2030-01-07",
    "date_end": "2030-06-30",
    "week_start": "2030-01-07",
    "slots": [
      {
        "id": "lab", "title": "实验课", "weekdays": [1],
        "start_minute": 540, "end_minute": 720,
        "week_from": 5, "week_to": 9, "parity": "odd",
        "location": "实验楼", "preparation_minutes": 40
      },
      {
        "id": "practice", "title": "练习", "weekdays": [6],
        "start_minute": 810, "end_minute": 900
      }
    ]
  }
}
```

- 每份日历至少一个时段。时段 `id` 在同一日历中唯一，用 1 至 64 位英文字母、数字、下划线或短横线。标题和地点最长 120 字，来源最长 160 字。
- 时刻按当地午夜起的分钟数填写。开始为 0 至 1439，结束为 1 至 1440，不能相同。结束较小时表示跨夜，例如 1320 到 360 是晚上 10 点到次日早上 6 点。夏令时重复的时刻取第一次，跳过的时刻顺延到第一个有效分钟。`preparation_minutes` 取 0 至 1440，默认 0。
- 每个时段选择 `weekdays` 或 `cycle_days`。星期从周一的 0 到周日的 6，可多选。教学周的 `week_start` 为第一周周一，`week_from` 和 `week_to` 从 1 起，`parity` 可取 `all`、`odd`、`even`。
- 轮班在日历上设 `cycle_start` 和 `cycle_length`，时段的 `cycle_days` 从 1 起。例如周期为 4，夜班取 `[1,2]`，第 3、4 天休班。周末和工作日都按同一轮换表计算。

## 调整与撤销

以下示例将第 5 周周二的原课表用于第 3 周周日，替换原有周日常规课程。实际请求使用新建回执里的 `id` 和最新 `revision`。

```json
{
  "request_key": "f8f81459-7302-4256-8b8a-999247e87b82",
  "action": "adjust",
  "schedule_id": "sch_example",
  "revision": 1,
  "adjustment": {
    "action": "borrow",
    "date_start": "2030-02-05",
    "date_end": "2030-02-05",
    "target_day": "2030-01-27",
    "replace_target": true,
    "scope": "organization",
    "source": "春季选修课调课通知",
    "notice_id": "spring-example-2030-01"
  }
}
```

所有调整都要写明 `source`、`date_start` 和 `date_end`。除放假和请假外，起止日期填同一天。`scope` 可取 `region`、`organization`（默认）、`personal`，分别表示地区、机构和个人。每份通知只适用于所选日历。地区通知需按实际年度和适用单位录入，系统不会自动套用其他单位或往年的假期。

| `adjustment.action` | 作用 |
| --- | --- |
| `holiday` | 暂停范围内的常规班次或课程，保留单独新增的值班或考试。可用 `slot_id` 限定一类时段。整表放假可用 `pause_cycle=true` 顺延轮换天数和教学周，重叠的假期只计一次，教学周按放假覆盖的周一计数 |
| `leave` | 扣除已确定的本人假期。全天可省略时刻，半天同时传 `start_minute`、`end_minute`，多日时按每天这个时段扣除。可指定 `slot_id`。凌晨的假期可扣掉前一晚夜班的尾段 |
| `skip` | 停掉当天对应安排。用 `slot_id` 指定当天这类时段，或用 `occurrence_id` 精确指向月历的某次安排。后者会跟随这次调班。请假拆成多段时，选中一段只停掉这一段 |
| `override` | 指定 `slot_id` 或 `occurrence_id`，只传需要修改的名称、成对起止时刻、地点或准备分钟数。空字符串清空地点，0 撤去提前准备。请假拆成多段后，用所选段的 `occurrence_id` 单独调整，夜班跨零点的后段按该段开始的当地日期改时。用 `slot_id` 整班调整时仍按实际请假时段扣除 |
| `move` | 将原日的常规安排移至 `target_day`，两天联动。可选单一 `slot_id` 并同时改时或改地点。整日互换传 `exchange=true`，不能同时选时段或替换目标日 |
| `borrow` | 将原日期的课表复制到 `target_day`。按照原教学周和轮换日取常规课程，即使原日放假也能借课。可用 `slot_id` 只借一节 |
| `add` | 新增独立的一次安排，提供 `title` 和起止时刻，可选填地点和准备时间 |

调班和借课默认保留目标日原有安排，`replace_target=true` 可替换同一份日历当天的常规时段。发生冲突时，明确针对本人的调整优先于机构和地区通知，机构优先于地区。同等优先级的明确停班会停掉相应班次，个人请假按实际交集扣除。其他单位的工作、私人预约和已发生的活动独立保留。撤销时只移除指定调整，已过去的部分留在原处。若某一班已经提前调到过去并开始，撤销不会在原日重复排班。

## 兼容、备份与回退

原有的 `POST /v1/life/calendar`、`PUT /v1/life/calendar/{entry_id}`、`PUT /v1/life/calendar/weekly/{entry_id}/{day}` 和 `DELETE /v1/life/calendar/{kind}/{entry_id}?revision=…` 继续用于旧版意向、同日预约和每周重复。新班表和课表使用上面的预览与确认接口。旧规则和已有单次例外无需手动迁移。

升级前保留完整 PostgreSQL 备份。班表、调整及重试回执保存在 `schedule_calendar_changes`，同刻发生的多项独立约定以 `schedule_segments.anchor_source_key` 区分。完整数据库备份同时保留这些记录。仅导出偏好设置无法恢复班表。

跨过迁移 `0179_schedule_rules` 回退时，如已有新日历记录，或同一时刻的多项独立约定无法用旧结构表达，迁移会停止。需要回到旧版时，请先保留当前数据库的完整备份，在独立数据库恢复升级前备份并核对数据。升级前备份不包含之后新增的日历变化。
