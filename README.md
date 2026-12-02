# 群聊关注点与公告助手 (`astrbot_plugin_group_radar`)

面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的多群静默监听、关注点归类、权威公告收录、专属知识库同步与定时日报插件。

插件在群聊中保持静默，不主动发言打扰群友；所有查询、日报推送与记录管理均限定在各群独立授权的管理员私聊会话中完成。

---

## 功能概览

- **多群独立配置与隔离**：通过 WebUI 模板列表配置多个群，每个群以唯一的 `group_key` 和 `group_umo` 独立管理关注点、公告规则、管理员权限、专属知识库、日报计划和本地数据视图。
- **静默监听与防抖归类**：合并同一成员在防抖窗口内的连续发言，借助 LLM 识别并归类到自定义的关注点（如故障、建议、文档反馈、想法等），自动去重合并相似反馈并统计反馈人数与次数；入队持久化，失败自动指数退避重试，重启后继续处理已入队的消息。
- **权威公告收录与知识库同步**：仅对群内指定的权威发布者（`authority_sender_ids`）启用公告捕获，支持显式前缀与语义识别、自动标记被取代的旧公告、按配置自动关闭已解决的关注点记录，并可将生效公告同步至该群专属的 AstrBot 知识库（失效或归档后自动清理对应文档）。
- **定时日报与可靠投递**：按群配置的时区和每日时间生成日报，支持空窗跳过、延迟补录（标记 `（补录）`）、推送异常兜底告警（可跨平台私聊）以及接收人下次私聊时自动被动补发。
- **私聊授权查询与管理**：支持授权管理员通过 `/gr` 命令或自然语言（只读 LLM 工具）查询关注点、公告和日报；所有写操作均要求管理员在私聊中亲自发送 `/gr` 命令，并完整记录审计日志。

---

## 环境与最低版本要求

以下版本要求根据插件元数据（`metadata.yaml`）与源码实际调用确认：

| 依赖项 | 最低要求 | 说明 |
| --- | --- | --- |
| **AstrBot** | `>= 4.30.0` | 来源：`metadata.yaml` 中声明的 `astrbot_version` |
| **Python** | `>= 3.11` | 源码使用 `datetime.UTC`、`asyncio.timeout` 等 3.11+ 标准库特性 |
| **SQLite** | `>= 3.38.0` | 源码使用 `unixepoch()` 函数（Python 3.11+ 内置 SQLite 通常已满足） |
| **额外依赖** | 无 | 仅使用 Python 标准库与 AstrBot 运行时 API；Windows 环境若系统缺少 IANA 时区库导致 `ZoneInfoNotFoundError`，请在 Python 环境中安装 `tzdata` |

---

## 安装

### 方式一：通过 AstrBot WebUI 安装

1. 打开 AstrBot 管理后台，进入 **插件管理**。
2. 选择「从链接安装」，填入 `https://github.com/lele183/astrbot_plugin_group_radar`。也可上传插件压缩包。
3. 安装完成后重载插件，进入插件配置页添加群配置并保存。

### 方式二：手动放置安装

1. 将 `astrbot_plugin_group_radar` 文件夹放置到 AstrBot 的插件目录 `data/plugins/` 下，目录结构如下：

   ```text
   data/plugins/
   └── astrbot_plugin_group_radar/
       ├── __init__.py
       ├── _conf_schema.json
       ├── main.py
       ├── metadata.yaml
       └── ...
   ```

2. 重启 AstrBot 或在管理后台重载插件。

> **提示**：默认安装后 `profiles` 为空列表，插件可正常启动但不会监听任何群；请先在 WebUI 中配置至少一个群并重载生效。

---

## 配置说明

插件提供全局开关 `enabled`（默认 `true`）和按群配置的模板列表 `profiles`。

### 1. 内置群模板

在 WebUI 中向 `profiles` 新增群配置时，可选择以下三种预设模板（也可在添加后任意增删改其中的 `watch_topics`）：

| 模板标识 (`__template_key`) | 模板名称 | 默认实体/版本标签 | 默认关注点 (`watch_topics`) |
| --- | --- | --- | --- |
| `game_community` | 游戏社群 | `角色或模块` / `游戏版本` | `bug`（故障，`open`/`resolved`/`wontfix`，允许公告自动关闭）、`feature`（建议，`open`/`accepted`/`implemented`/`wontfix`） |
| `software_feedback` | 软件反馈群 | `模块或平台` / `软件版本` | `bug`（故障，允许公告自动关闭）、`feature`（建议）、`ux_doc`（体验与文档，`open`/`replied`/`archived`） |
| `custom_watch` | 自定义社群 | `主题` / *(留空省略)* | `idea`（想法，`open`/`replied`/`archived`） |

### 2. 群配置字段说明

| 字段 | 类型 | 默认值 | 必填与校验规则 |
| --- | --- | --- | --- |
| `group_key` | `string` | `""` | **必填，全局唯一**。正则 `^[a-zA-Z][a-zA-Z0-9_-]{0,47}$`（英文字母开头，1–48 位）。用于数据隔离与命令指定群，建群后请保持固定 |
| `display_name` | `string` | `""` | 群显示名称；留空时默认使用 `group_key` |
| `group_umo` | `string` | `""` | **必填，全局唯一**。群会话 UMO，格式必须为 `<platform_id>:GroupMessage:<group_id>` |
| `domain_context` | `text` | 因模板而异 | 群讨论范围描述，提供给分类 LLM 理解上下文 |
| `entity_label` | `string` | 因模板而异 | 实体字段的语义名称（如 `角色或模块`、`模块或平台`、`主题`） |
| `version_label` | `string` | 因模板而异 | 版本字段的语义名称；留空时公告知识库文档中省略版本行 |
| `notices_enabled` | `bool` | `true` | 是否启用公告收录与管理。与 `watch_topics` 至少需启用其一 |
| `authority_sender_ids` | `list[str]` | `[]` | 群内权威公告发布者的发送者 ID 列表（`sender_id` / `user_id`，非完整 UMO） |
| `notice_triggers` | `list[str]` | `["#公告", "【公告】", "[公告]"]` | 显式公告前缀列表。权威发布者以这些前缀开头时直接视为正式公告 |
| `notice_criteria` | `text` | 权威发布者明确公布的、对全群有效的更新或决定。 | 判断未带前缀的权威发布者消息是否为正式公告的标准 |
| `kb_name` | `string` | `""` | 本群专属公告知识库名称；留空仅存本地。多群不可同名（不区分大小写） |
| `embedding_provider_id` | `string` | `""` | 当 `kb_name` 对应知识库不存在时，自动创建所使用的向量模型 Provider ID；若知识库已存在可留空 |
| `llm_provider_id` | `string` | `""` | 分类与公告判定使用的聊天模型 Provider ID；留空则使用该群当前聊天模型 |
| `debounce_sec` | `float` | `7.0` | 同一成员连续消息合并防抖秒数，范围 `0`–`300`（单批最多合并 8 条） |
| `manager_umos` | `list[str]` | `[]` | 可查询和管理本群的管理员私聊 UMO 列表，每项必须为 `<platform_id>:FriendMessage:<user_id>` |
| `digest_enabled` | `bool` | `false` | 是否启用日报及 `/gr digest`。开启时必须填写 `daily_report_target_umo` |
| `daily_report_time` | `string` | `"22:00"` | 每日日报切分与推送时间，24 小时制 `HH:MM`（`00:00`–`23:59`） |
| `daily_report_timezone` | `string` | `"America/New_York"` | 合法 IANA 时区名（如 `Asia/Shanghai`、`UTC`、`America/New_York`） |
| `daily_report_target_umo` | `string` | `""` | 日报接收人私聊 UMO，格式必须为 `<platform_id>:FriendMessage:<user_id>` |
| `fallback_alert_umo` | `string` | `""` | 日报主动推送失败/超时时的兜底告警私聊 UMO（可跨平台），格式须为 `<platform_id>:FriendMessage:<user_id>` |
| `skip_push_if_empty` | `bool` | `true` | 窗口内无新增公告与关注点记录时是否跳过推送 |
| `max_digest_chars` | `int` | `1400` | 单条推送日报最大字符数，范围 `100`–`10000`；超长时截断并附全文查询命令 |
| `use_markdown` | `bool` | `false` | 推送日报/兜底告警/测试消息时是否启用 `MessageChain.use_markdown` |
| `watch_topics` | `template_list` | 因模板而异 | 本群关注点列表，字段见下表 |

### 3. 关注点 (`watch_topics`) 字段说明

| 字段 | 类型 | 默认值 | 说明与校验规则 |
| --- | --- | --- | --- |
| `key` | `string` | `""` | **必填，群内唯一**。正则 `^[a-zA-Z][a-zA-Z0-9_-]{0,47}$`，不可使用 `all` 或 `none` |
| `label` | `string` | `""` | **必填非空**。关注点显示名称 |
| `description` | `text` | `""` | 归类规则描述，告知分类 LLM 哪些消息应归入此类 |
| `statuses` | `list[str]` | `["open", "archived"]` | **必填非空列表**。该关注点允许使用的状态短标识 |
| `default_status` | `string` | `"open"` | 新记录默认状态，必须包含在 `statuses` 中 |
| `auto_resolve_on_notice` | `bool` | `false` | 是否允许权威公告自动关闭该类记录。设为 `true` 时，自动从非默认状态中优先选用 `resolved`、`implemented`、`done`、`closed`、`completed`（若均不存在且仅剩 1 个其他状态则选用该状态） |

---

## 配置与合成示例

> 以下示例均使用通用占位值（如 `qq:GroupMessage:10000001`、`qq:FriendMessage:20000001`、`discord:FriendMessage:30000001`）。实际配置时，可在目标群或私聊中使用 AstrBot 内置命令（如 `/sid`）查看真实的 `unified_msg_origin`（UMO）和发送者 ID。

### 示例一：单群基础配置（软件反馈群 + 定时日报）

适合快速上手：仅监控一个反馈群，开启日报，公告仅存本地不接知识库。

```json
{
  "enabled": true,
  "profiles": [
    {
      "__template_key": "software_feedback",
      "group_key": "app_beta",
      "display_name": "示例产品测试群",
      "group_umo": "qq:GroupMessage:10000001",
      "domain_context": "测试用户反馈桌面端与移动端的使用异常、功能建议和文档问题。",
      "entity_label": "模块或平台",
      "version_label": "客户端版本",
      "notices_enabled": true,
      "authority_sender_ids": ["20000001"],
      "notice_triggers": ["#公告", "【公告】", "[公告]"],
      "notice_criteria": "维护者明确发布的版本更新、维护通知、已知问题修复说明或测试规则变更。",
      "kb_name": "",
      "embedding_provider_id": "",
      "llm_provider_id": "",
      "debounce_sec": 7.0,
      "manager_umos": ["qq:FriendMessage:20000001"],
      "digest_enabled": true,
      "daily_report_time": "21:30",
      "daily_report_timezone": "Asia/Shanghai",
      "daily_report_target_umo": "qq:FriendMessage:20000001",
      "fallback_alert_umo": "",
      "skip_push_if_empty": true,
      "max_digest_chars": 1400,
      "use_markdown": false
    }
  ]
}
```

### 示例二：多群合成配置（自定义关注点 + 专属知识库 + 跨平台兜底）

展示如何将两个不同场景的群组合在同一实例中：一个群启用专属知识库同步和跨平台兜底告警，另一个群完全自定义关注点并关闭公告功能。

```json
{
  "enabled": true,
  "profiles": [
    {
      "__template_key": "game_community",
      "group_key": "game_club",
      "display_name": "示例游戏交流群",
      "group_umo": "qq:GroupMessage:10000002",
      "domain_context": "玩家反馈玩法缺陷、平衡性建议，以及官方维护与版本公告。",
      "entity_label": "角色或玩法模块",
      "version_label": "游戏版本",
      "notices_enabled": true,
      "authority_sender_ids": ["20000001", "20000002"],
      "notice_triggers": ["#公告", "【公告】", "[公告]"],
      "notice_criteria": "官方或管理员明确公布的版本更新、停服维护、活动排期或缺陷修复说明。",
      "kb_name": "game_club_notices",
      "embedding_provider_id": "your_embedding_provider_id",
      "llm_provider_id": "your_fast_chat_provider_id",
      "debounce_sec": 8.0,
      "manager_umos": [
        "qq:FriendMessage:20000001",
        "discord:FriendMessage:30000001"
      ],
      "digest_enabled": true,
      "daily_report_time": "22:00",
      "daily_report_timezone": "Asia/Shanghai",
      "daily_report_target_umo": "qq:FriendMessage:20000001",
      "fallback_alert_umo": "discord:FriendMessage:30000001",
      "skip_push_if_empty": true,
      "max_digest_chars": 1400,
      "use_markdown": false,
      "watch_topics": [
        {
          "__template_key": "topic",
          "key": "bug",
          "label": "故障",
          "description": "可复现的异常、卡死、闪退或数值表现与预期不符的问题",
          "statuses": ["open", "resolved", "wontfix"],
          "default_status": "open",
          "auto_resolve_on_notice": true
        },
        {
          "__template_key": "topic",
          "key": "balance",
          "label": "平衡建议",
          "description": "针对具体角色、道具或关卡难度的数值调整建议",
          "statuses": ["open", "reviewing", "adopted", "archived"],
          "default_status": "open",
          "auto_resolve_on_notice": false
        }
      ]
    },
    {
      "__template_key": "custom_watch",
      "group_key": "study_group",
      "display_name": "示例学习打卡群",
      "group_umo": "discord:GroupMessage:40000001",
      "domain_context": "群成员分享学习资料、提出答疑主题和线下活动提案。",
      "entity_label": "主题方向",
      "version_label": "",
      "notices_enabled": false,
      "authority_sender_ids": [],
      "notice_triggers": [],
      "notice_criteria": "",
      "kb_name": "",
      "embedding_provider_id": "",
      "llm_provider_id": "",
      "debounce_sec": 10.0,
      "manager_umos": ["discord:FriendMessage:30000001"],
      "digest_enabled": false,
      "daily_report_time": "22:00",
      "daily_report_timezone": "Asia/Shanghai",
      "daily_report_target_umo": "",
      "fallback_alert_umo": "",
      "skip_push_if_empty": true,
      "max_digest_chars": 1400,
      "use_markdown": false,
      "watch_topics": [
        {
          "__template_key": "topic",
          "key": "faq",
          "label": "高频疑问",
          "description": "值得整理进常见问答的具体知识点问题",
          "statuses": ["open", "answered", "archived"],
          "default_status": "open",
          "auto_resolve_on_notice": false
        },
        {
          "__template_key": "topic",
          "key": "resource",
          "label": "资料推荐",
          "description": "成员推荐的书籍、课程、开源项目或工具",
          "statuses": ["open", "collected", "archived"],
          "default_status": "open",
          "auto_resolve_on_notice": false
        }
      ]
    }
  ]
}
```

---

## 群与管理员权限机制

本插件采用严格的**按群隔离 + 私聊授权**权限模型：

1. **私聊管理员白名单 (`manager_umos`)**
   - 只有 `unified_msg_origin` 精确命中某群 `manager_umos` 的**私聊会话**（`:FriendMessage:`）才可以查询或管理该群。
   - **群聊内无法执行管理操作**：即便管理员本人在群里发送 `/gr` 或向机器人提问，由于群会话 UMO 为 `:GroupMessage:`，也不会触发任何回复或暴露雷达工具。
   - **不继承 AstrBot 全局管理员**：权限完全由各群配置中的 `manager_umos` 独立控制。
   - **支持多群与跨平台管理**：同一个私聊 UMO 可加入多个群的 `manager_umos`；管理私聊与被监听群可以位于不同消息平台。每个管理员仅能访问自己被授权的群。

2. **群内权威公告发布者 (`authority_sender_ids`)**
   - 仅控制群聊中哪些成员的发言会进入公告识别流程。
   - 填写的是群内发送者 ID（`sender_id`），与 `manager_umos` 彼此独立：权威发布者若不在 `manager_umos` 中，不能私聊管理记录；管理员若不在 `authority_sender_ids` 中，其在群内的发言不会自动收录为公告（但可在私聊通过 `/gr notice` 手动录入）。

3. **LLM 工具隔离与只读保护**
   - 在每次 LLM 请求前（`on_llm_request`），插件会对无权管理任何群的会话自动剔除全部 `radar_*` 工具。
   - 所有注册给 LLM 的工具均为**只读**，且每次调用都会重新校验当前会话权限与目标 `group_key` 归属。
   - 任何写操作（改状态、录公告、归档公告等）都**不能**由 LLM 直接执行，必须由管理员在私聊亲自发送 `/gr` 命令完成，以防群内恶意内容通过提示词注入篡改数据。

---

## 操作指南

所有操作均在授权管理员与机器人的**私聊会话**中执行。

### 1. `/gr` 命令总览

**群标识省略规则**：
- 若当前私聊仅管理 **1 个群**，子命令后的 `[群标识]` 可省略（也可显式填写）。
- 若当前私聊管理 **多个群**，除 `/gr` 和 `/gr groups` 外，其余子命令后**必须**紧跟 `<群标识>`（即配置中的 `group_key`）。

| 命令语法 | 说明 | 前置条件 |
| --- | --- | --- |
| `/gr` 或 `/gr groups` | 列出当前私聊有权管理的群（`group_key · display_name`） | 位于任一群的 `manager_umos` |
| `/gr status [群标识]` | 查看群统计摘要（公告数、未同步数、提及数、审计日志数、待补发日报数、各关注点 `open`/`total` 统计） | 无额外参数 |
| `/gr digest [群标识] [today\|latest\|YYYY-MM-DD]` | 查看日报：默认 `today`（上次截点至今的实时预览）；`latest`（最近一条已生成日报，无记录时回退 `today`）；`YYYY-MM-DD`（优先返回当日归档日报，否则按该日窗口实时预览） | 该群已启用 `digest_enabled` |
| `/gr list [群标识] [topic] [status] [keyword]` | 按关注点、状态和关键词列出记录（最多返回 20 条，每条附最多 2 条原话摘录） | 位置参数按序传入，可用 `all` 占位 |
| `/gr notices [群标识] [status] [keyword]` | 查询公告（默认最多 15 条）。`status` 可选 `active`（默认）、`superseded`、`archived`、`all` | 该群已启用 `notices_enabled` |
| `/gr done [群标识] <记录ID> <状态>` | 更新指定关注点记录的状态并写入审计日志 | `<记录ID>` 为纯数字；`<状态>` 须属于该记录关注点的合法 `statuses` |
| `/gr notice [群标识] -- <公告正文>` | 手动录入一条生效公告（摘要取正文前 160 字），配置了知识库时立即尝试同步 | 该群已启用 `notices_enabled`；`--` 为必需分隔符 |
| `/gr archive [群标识] <公告ID>` | 将公告归档（`archived`），配置了知识库时同步删除对应知识库文档 | 该群已启用 `notices_enabled`；`<公告ID>` 为纯数字 |
| `/gr sync-kb [群标识]` | 手动同步待上传的生效公告，并清理待删除的旧知识库文档 | 该群已启用 `notices_enabled` 且配置了非空 `kb_name` |
| `/gr push-test [群标识]` | 向 `daily_report_target_umo` 发送一条测试消息，验证主动推送通道 | 该群已启用 `digest_enabled` |

### 2. 已核验的命令示例

**单群管理员示例**（可省略 `[群标识]`）：

```text
/gr
/gr status
/gr digest
/gr digest latest
/gr digest 2026-05-01
/gr list
/gr list bug
/gr list bug open
/gr list all open 闪退
/gr notices
/gr notices all 维护
/gr done 12 resolved
/gr notice -- 今晚 23:00 进行例行维护，预计持续 30 分钟。
/gr archive 5
/gr sync-kb
/gr push-test
```

**多群管理员示例**（子命令后必须指定 `<群标识>`，以下以 `game_club` 为例）：

```text
/gr groups
/gr status game_club
/gr digest game_club today
/gr digest game_club 2026-05-01
/gr list game_club bug open 闪退
/gr list game_club all all 登录
/gr notices game_club active
/gr notices game_club archived 活动
/gr done game_club 12 resolved
/gr notice game_club -- v1.2 补丁已上线，修复了登录闪退问题。
/gr archive game_club 5
/gr sync-kb game_club
/gr push-test game_club
```

> **参数注意**：
> - `/gr list` 和 `/gr notices` 使用空格切分位置参数，因此**不支持含空格的关键词**；如果只想填后面的参数，前面的位置请用 `all`（或合法状态值）占位。
> - 若单群管理员的某个参数恰好与该群 `group_key` 同名，会被优先解析为群标识；此时显式写出群标识即可避免歧义。

### 3. 私聊自然语言查询（LLM 工具）

授权管理员也可以直接在私聊中用自然语言提问（例如“帮我查一下最近 7 天 `game_club` 未解决的故障，翻到第二页”或“看看昨天的日报”），机器人会自动调用以下只读工具：

| 工具名 | 作用 | 可选参数 |
| --- | --- | --- |
| `radar_list_groups` | 列出当前私聊有权管理的群 | `group_key` |
| `radar_query_items` | 查询关注点记录（支持按天数筛选与分页） | `group_key`、`topic`、`status`、`keyword`、`days`、`limit`（1–50）、`offset` |
| `radar_get_digest` | 读取日报（`today`、`latest` 或 `YYYY-MM-DD`） | `group_key`、`target` |
| `radar_list_notices` | 查询群公告 | `group_key`、`status`、`keyword`、`limit`（1–50） |
| `radar_manage_record` | 返回 `/gr` 写命令格式说明（不直接写入数据） | `group_key` |

---

## 定时报告与公告同步机制

### 1. 定时日报调度

- **轮询周期**：后台调度任务每 **30 秒** 检查一次各群日报窗口是否到期。
- **窗口与时区**：按群配置的 `daily_report_timezone` 和 `daily_report_time` 计算 `(前一日 HH:MM, 当日 HH:MM]` 窗口（自动处理夏令时）。
- **首次初始化**：首次启动且无历史截点时，会以当前时间作为初始截点，等待下一个到达 `daily_report_time` 的时刻再生成首次日报，不会回溯历史多天。
- **离线追赶与补录**：
  - 服务停机错过多个截止点后，重启时会按错过的每个窗口依次生成日报记录并推进截点。
  - 若某条消息因防抖或重试延迟入库、错过了原本所属窗口的截点，它会在下一期日报中被自动捞取并标注 `（补录）`，避免遗漏。
- **空窗跳过**：开启 `skip_push_if_empty` 且窗口内无新增公告和关注点时，记为 `skipped_empty` 而不推送空白消息。

### 2. 投递可靠性、兜底告警与被动补发

- **防重复推送**：主动发送前先将本次投递原子标记为 `unknown`，发送超时限制为 20 秒。
  - 适配器接受发送：标记 `adapter_returned` 并记录确认时间。
  - 适配器返回失败或抛出异常：标记 `failed_pending_passive`，进入待被动补发队列。
  - 超时或发送期间进程中断：保持 `unknown`（不再自动重发，避免重复刷屏）。
- **兜底告警 (`fallback_alert_umo`)**：当日报主动推送结果为 `failed_pending_passive` 或 `unknown` 时，自动向兜底私聊发送异常提醒及日报内容（受 `max_digest_chars` 截断限制）。
- **被动补发**：对状态为 `failed_pending_passive` 的未送达日报，当 `daily_report_target_umo` 对应接收人**下次向机器人发起任意私聊消息**时，插件会自动在同一会话中汇总补发待补发日报目录（含对应 `/gr digest <group_key> <date>` 命令）及首条日报内容片段。若积压过多超出单条字符预算，未发完的条目会保留至下次私聊继续补发。

### 3. 公告与知识库同步

- 权威发布者在群内发言时：
  - 若以 `notice_triggers` 任一前缀开头，即使分类 LLM 失败或超时也会降级收录（取去前缀后的前 160 字作为摘要）。
  - 未带前缀时，由分类 LLM 结合 `notice_criteria` 判断是否为正式公告。
  - 公告正文同时满足 LLM 关联判定与规则校验（明确完成/取代措辞、无猜测/否定/疑问词、且与候选记录关键词相关）时，才会自动将旧公告标为 `superseded`，或将开启 `auto_resolve_on_notice` 的关注点记录更新为目标关闭状态。
- 知识库后台补偿：每 **10 个调度周期（约 5 分钟）** 自动对启用了公告且知识库就绪的群执行一次 `sync_pending()`，重试未上传的生效公告并清理已取代/已归档公告的旧知识库文档。

---

## 数据与隐私

### 1. 本地持久化存储

插件通过 `StarTools.get_data_dir("astrbot_plugin_group_radar")` 在 AstrBot 插件数据目录中创建单一 SQLite 数据库文件 `group_radar.db`（WAL 模式），按 `group_key` 隔离各群数据，主要包含以下数据表：

| 数据表 | 存储内容 |
| --- | --- |
| `notices` | 公告原文、摘要、发布者昵称/ID、来源消息 ID、版本号、状态、知识库文档 ID 与同步状态 |
| `feedback_items` | 归类后的关注点标题、摘要、实体/版本标签、状态、提及次数、独立反馈人数、起止时间 |
| `feedback_mentions` | 归类命中的原话、发言人昵称/ID、平台/群/消息/批次 ID 与时间戳 |
| `digest_deliveries` | 历史日报全文、窗口时间、接收人 UMO、主动/被动/兜底投递状态与错误信息 |
| `audit_logs` | 公告创建/取代及状态变更的操作人 UMO/ID 与变更前后 JSON 快照 |
| `radar_bursts` / `radar_inbox` | 防抖与重试缓冲队列；**批次处理完成后会清空 `radar_inbox.payload`**，仅保留 `message_id` 用于幂等去重，不长期留存被忽略的闲聊原文 |
| `radar_kb_owner` / `radar_kb_cleanup` | 公告与知识库文档的归属及待删除凭证账本 |
| `kv_state` | 各群运行状态键值（如 `last_cutoff_ts`） |

### 2. 数据流向与隐私提醒

- **发送至 LLM 的内容**：群内未被本地规则忽略的纯文本消息（已剥离常见引用前缀行，跳过机器人自身消息、`/` 命令和纯寒暄短句）及少量同群候选记录摘要，会发送给所配置的分类模型（`llm_provider_id` 或群当前聊天模型）做结构化分类。
- **写入知识库的内容**：配置 `kb_name` 后，生效公告会被格式化为 Markdown（含公告编号、发布时间、发布人、可选版本、摘要和原文）上传至 AstrBot 知识库并交由对应向量模型处理。
- **合规建议**：
  - 在正式群聊启用前，建议向群成员明确告知消息汇总范围与用途。
  - `group_radar.db` 包含群成员发言原话、发送者 ID/昵称及管理员审计记录，请妥善保护服务器数据目录访问权限，避免将数据库文件或含真实 UMO 的配置提交至公开仓库。

---

## 平台支持边界

插件本身不绑定特定聊天平台，但依赖 AstrBot 适配器满足以下约定：

| 维度 | 支持边界与注意事项 |
| --- | --- |
| **UMO 格式要求** | 群聊 UMO 必须为 `<platform_id>:GroupMessage:<group_id>`；管理员、日报接收人和兜底告警 UMO 必须为 `<platform_id>:FriendMessage:<user_id>`。若某平台适配器使用其他会话类型标识，将无法通过配置校验或触发监听/被动补发 |
| **消息内容类型** | 仅提取消息链中的 `Plain` 纯文本组件（无组件列表时回退 `message_str`），并过滤常见引用行（`[引用...]`、`「...」:`、`> `）。**不会解析图片、语音、文件、表情包、合并转发或卡片消息** |
| **主动推送能力** | 定时日报、兜底告警与 `/gr push-test` 依赖适配器支持 `context.send_message(target_umo, chain)` 主动发起私聊。若目标平台限制机器人主动私聊（例如部分官方机器人通道或非好友限制），请配置跨平台 `fallback_alert_umo`，或等待接收人私聊触发被动补发 |
| **Markdown 渲染** | `use_markdown` 默认为 `false`（纯文本，兼容性最好）。开启后显示效果取决于目标平台适配器是否支持 Markdown 消息 |
| **知识库集成** | 依赖 AstrBot 内置 `kb_manager` 正常运行；未配置或知识库未就绪时不影响本地收录与查询 |

---

## 常见问题（FAQ）

<details>
<summary><strong>1. 在群里发 <code>/gr</code> 为什么没有任何回复？</strong></summary>

这是安全设计。`/gr` 命令仅响应配置在 `manager_umos` 中的**私聊会话**（`:FriendMessage:`）；任何未授权会话（包括被监听的群聊本身）发送 `/gr` 都会被静默忽略。

</details>

<details>
<summary><strong>2. 保存配置后插件加载失败并报 <code>ValueError</code> 怎么办？</strong></summary>

请逐项对照配置校验规则排查：
- `group_key` 须为英文字母开头、1–48 位字母/数字/`_`/`-`，且各群不重复；
- `group_umo` 必须包含 `:GroupMessage:`，且各群不重复；
- `manager_umos`、`daily_report_target_umo`、`fallback_alert_umo` 必须包含 `:FriendMessage:`；
- 开启 `digest_enabled` 时必须填写 `daily_report_target_umo`；
- `daily_report_timezone` 须为合法 IANA 时区（Windows 报 `ZoneInfoNotFoundError` 时请安装 `tzdata`）；
- `debounce_sec` 须在 `0`–`300` 之间，`max_digest_chars` 须在 `100`–`10000` 之间；
- 每个群至少启用 `notices_enabled` 或配置 1 个合法的 `watch_topics`；
- 各群的 `kb_name` 不可重复（不区分大小写）。

</details>

<details>
<summary><strong>3. 管理多个群时发送 <code>/gr status</code> 提示“请在子命令后指定群标识”？</strong></summary>

当同一个私聊账号同时位于多个群的 `manager_umos` 中时，除 `/gr` 和 `/gr groups` 外，所有子命令后都必须紧跟 `<群标识>`（即 `group_key`），例如 `/gr status game_club`。

</details>

<details>
<summary><strong>4. 私聊让 AI 帮忙修改记录状态或发布公告，为什么 AI 只给出命令用法？</strong></summary>

所有注册给 LLM 的 `radar_*` 工具均设计为只读，以防止群聊内容通过提示词注入触发越权写入。请直接在管理员私聊中亲自发送 `/gr done`、`/gr notice` 或 `/gr archive` 命令。

</details>

<details>
<summary><strong>5. 群里发了 <code>#公告</code> 为什么没有被收录？</strong></summary>

请检查：
1. 该群配置中 `notices_enabled` 是否为 `true`；
2. 发言人的 `sender_id` 是否已加入 `authority_sender_ids`（注意是发送者 ID，不是完整 UMO）；
3. 消息正文在去掉前缀后是否为空，或消息是否以 `/` 开头（以 `/` 开头的群消息会被当作命令忽略）。

</details>

<details>
<summary><strong>6. 配置了 <code>kb_name</code> 但公告一直显示待同步或同步失败？</strong></summary>

- 若该知识库尚未创建，必须同时填写有效且已在 AstrBot 中配置的 `embedding_provider_id`，否则无法自动创建知识库；若知识库已在 AstrBot 后台提前建好，请确认 `kb_name` 与现有知识库名称完全一致。
- 若中途修改了某群的 `kb_name` 或删除重建了同名知识库导致内部 `kb_id` 变化，插件会拒绝跨库操作旧公告文档。
- 修复配置并重载后，可执行 `/gr sync-kb [群标识]` 手动重试同步。

</details>

<details>
<summary><strong>7. 定时日报没有按时收到怎么办？</strong></summary>

1. 确认 `digest_enabled` 已开启，且 `daily_report_time` 与 `daily_report_timezone` 设置正确；
2. 若开启了 `skip_push_if_empty`，当窗口内没有新增记录时会跳过推送；
3. 在私聊发送 `/gr push-test [群标识]` 测试主动私聊通道是否可用；
4. 在私聊发送 `/gr digest [群标识] latest` 查看最近一期日报的生成与投递状态。

</details>

---

## 已知限制

1. **仅支持纯文本提取**：群聊中的图片、语音、文件、合并转发、小程序和表情包内容不会被提取或归类。
2. **修改配置后需重载生效**：群路由、配置校验、数据库视图与定时调度在插件初始化阶段建立，修改 WebUI 配置后需重载插件或重启 AstrBot 才会生效。
3. **归类精度受限于所选 LLM**：关注点分类、重复合并、无前缀公告识别及公告自动关单依赖所选聊天模型稳定输出合法 JSON。单次分类超时为 25 秒，失败后按指数退避自动重试（单次最大退避间隔 900 秒）。
4. **不提供命令级编辑文本、物理删除与自动过期清理**：目前可通过命令修改关注点状态和归档公告，但无法通过命令修改已记录的标题/摘要、删除单条记录或自动清理历史数据。
5. **命令模式查询参数限制**：`/gr list` 与 `/gr notices` 采用空格分隔的位置参数，关键词不支持空格，也不支持在命令中指定 `days`、`limit`、`offset`（需分页或按天数筛选请通过私聊自然语言触发 `radar_query_items` 工具）。
6. **`unknown` 投递状态不自动重推**：当主动推送日报因适配器超时（20 秒）或进程中断停留在 `unknown` 状态时，为防重复推送不会自动重发，也不会进入被动补发队列；如需感知异常请配置 `fallback_alert_umo`，并可通过 `/gr digest` 手动查阅全文。
7. **`group_key` 与 `kb_name` 不支持热迁移**：修改已有群的 `group_key` 会被视为新群（旧记录仍保留在原 `group_key` 下）；修改已同步公告所在群的 `kb_name` 或重建同名知识库会导致历史文档的归属校验报错。
8. **规则防误判主要覆盖中英文常见表达**：公告自动关闭关注点、旧公告取代判定及寒暄过滤内置了中英文关键词与中文二元切分匹配规则，其他语言或高度口语化的隐含表达可能不会被自动关联，可由管理员私聊用 `/gr done` / `/gr archive` 手动维护。
