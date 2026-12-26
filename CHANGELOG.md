# 📑 更新日志 · 心跳日程伴侣 (`astrbot_plugin_mindful_mate`)

本项目遵循语义化版本规范，记录 **💓 心跳日程伴侣 (`astrbot_plugin_mindful_mate`)**（演进自 `astrbot_plugin_schedule`）每一次迭代的功能新增、架构升级与问题修复。自 `v2.2.0` 起，发布压缩包统一采用 **`astrbot_plugin_mindful_mate_v<版本号>.zip`** 命名格式（压缩包内顶层目录名固定为 `astrbot_plugin_mindful_mate/`，方便直接上传覆盖更新）。

---

## [v2.18.1] - 2026-12-26
### 💓 轨道 B 决策支持读取最新完整健康指标，不再局限于 4 类异常事件
- **注入最新完整健康指标明细**（[health_snapshot.py](health_snapshot.py)）：
  - 新增 `_format_metrics_summary()`（分组输出「今日活动 / 实时与近期生理 / 睡眠与恢复 / 最近运动」，自动过滤运维字段 `re_login_due_in_days` 并为瞬时心率/压力重算实时相对时间），`metrics` 为空时自动从 `prompt_summary` 正文兜底；
  - 每次轨道 B 评估都会在状态卡中附上全部最新健康数据及可选重点变动事件，由决策模型结合日程与近期对话综合判断；
  - `build_wakeup_health_guidance()` 优先使用最新完整指标摘要，确保零异常事件时选择 `health_care` 也能向主聊天模型交接完整背景。
- **放宽 `health_care` 安全守卫与优化展示**（[proactive_engine.py](proactive_engine.py)、[app.js](views/schedule-manager/app.js)）：
  - `health_care` 硬守卫改为校验 `has_health_data`（仅在未启用/未锁定/缺失/过期无有效快照时拦截，允许决策模型基于完整最新指标自由判断）；保留事件指纹去重与 `likely_resting` 前置拦截；
  - 设置页健康状态徽章、评估日志与判别试测卡片新增显示实际读取的指标数量（如 `已读取 N 项最新指标 · 0 条异常事件`）。

---

## [v2.18.0] - 2026-12-26
### 💓 轨道 B 新增可选健康感知联动（严格隐私模式 + 休息前置拦截）
- **新增弱依赖只读快照加载器 `health_snapshot.py`**（[health_snapshot.py](health_snapshot.py)）：
  - 默认自动探测同级 `plugin_data/astrbot_plugin_health_pulse/health_snapshot.json`（支持设置页手动覆盖路径），带 `mtime_ns + size` 内存缓存与完整容错（缺失、损坏、版本不兼容、超 TTL 均零抛错静默降级）；
  - 精准适配健康插件实际 `schema_version: "1.0"` 契约：自动排除 `type/severity == "normal"` 占位事件、逐条校验事件独立 `expires_at`、基于当前时间重算 `generated_at`/`ha_last_synced_at` 耗时，并在 `prompt_summary` 为空时自动回退为事件标签摘要；
  - 默认关闭 `health_integration_enabled`，轨道 A 30 秒硬闹钟、日常聊天无感看板、`@llm_tool` 与 `/课表` 指令均零改动。
- **存储层增加联动配置与指纹去重**（[storage.py](storage.py)）：
  - `settings.json` 新增 `health_integration_enabled`（默认 `false`）、`health_snapshot_path`、`health_snapshot_ttl_min`（默认 `240`）、`health_rest_dnd_enabled`（默认 `true`）、`health_consumed_retention_days`（默认 `7`）；
  - `state.json` 新增 `consumed_health_events` 记录已成功触发主动关心的事件 `fingerprint`（超期自动清理，支持一键重置）。
- **轨道 B 决策与两段式唤醒闭环**（[proactive_engine.py](proactive_engine.py)）：
  - **严格隐私模式**：仅在已锁定目标私聊会话（`pinned_umo` 非空且等于目标会话）时读取健康快照，否则静默跳过（状态 `session_not_pinned`）；
  - **休息状态前置拦截**：开启休息防打扰增强且快照 `rest_hint == "likely_resting"` 时，前置拦截轨道 B 巡检（不调用决策模型、零 Token 消耗，写入可折叠评估日志；干跑试测时保留调用并展示前置拦截提示）；
  - **三向权重与反幻觉守卫**：决策状态卡仅附加未消费新鲜健康事件标签与已关心事件防复读标注，新增 `topic_category="health_care"` 与硬守卫（无新鲜事件时禁止 `health_care` 强行搭话）；
  - **两段式上下文交接与消费闭环**：仅当本次决策命中健康关心时，才在本次主动唤醒临时 `reason` 中注入实时耗时重算的健康摘要与自然日常口吻/时效约束；仅在消息确认发出后写入已消费指纹。
- **侧边栏 WebUI 与日志可观测性扩展**（[main.py](main.py)、[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)、[style.css](views/schedule-manager/style.css)）：
  - 「⚙️ 设置 → 决策模型」新增「💓 健康感知联动」卡片（开关、实时连通状态只读徽章、休息防打扰开关、路径覆盖、TTL 与重置已消费指纹按钮）；
  - 「📋 评估日志」卡片与展开详情补充展示 `health_meta`（快照状态、新鲜度、可见新鲜事件、休息拦截标记与已消费指纹）；
  - `proactive/settings` 新增 `refresh_health_status` 与 `reset_health_fingerprints` 接口，`overview` 与 `test_judge` 返回健康诊断状态。

---

## [v2.17.5] - 2026-12-25
### 🛡️ 基于 `send_message_to_user` 调用状态彻底拦截主动唤醒收尾独白
- **根治主动唤醒末尾泄漏“心里话/内部总结”问题**（[main.py](main.py)、[proactive_engine.py](proactive_engine.py)）：
  - 在 `ProactiveEngine` 新增按 UMO 隔离的每轮 `send_message_to_user` 发送状态标记（随主动轮次结束自动清理）；
  - 在 `@filter.on_llm_request()` 中仅扫描当前轮次（最后一条 `user` 消息之后）的 `req.contexts`（不改写 `system_prompt` 与 `func_tool`，**KV 前缀缓存 100% 不受影响**），一旦发现本轮已通过 `send_message_to_user` 发过正文（兼容 `tool_calls` 与 `Message sent to session` 工具结果），立即置位；
  - 在 `@filter.on_decorating_result()` 中，若命中该标记且待发结果不含媒体段，无论模型最终输出的是 `Task complete`、内心独白还是复读总结，统一静默清空 `chain`；未调用过 `send_message_to_user` 的主动回复与普通聊天 100% 原样放行。
- **优化主动唤醒提示词尾注**（[proactive_engine.py](proactive_engine.py)）：
  - 去掉容易诱发角色自言自语的“简短收尾”，改为明确提示若已由工具发出正文则仅回复 `DONE`（既省输出 Token 又与状态拦截双保险）。

---

## [v2.17.4] - 2026-12-24
### 🧹 静默拦截 Agent 收尾状态废话（`Task complete` / `Done.`）
- **新增 `@filter.on_decorating_result()` 纯状态词静默过滤器**（[main.py](main.py)、[proactive_engine.py](proactive_engine.py)）：
  - 当定时任务或主动唤醒通过语音 / `send_message_to_user` 工具提前发送完内容后，模型在收尾轮次偶尔吐出的 `Task complete`、`Task completed.`、`Message sent.` 等无意义英文状态词将被静默清空（系统/主动轮次同时拦截 `Done.`、`任务已完成。` 等短词）；
  - 仅在消息不含任何媒体段（语音/图片等）且整条纯文本精确匹配收尾词时触发，零误伤正常中英文对话、不影响前缀缓存、不调用 `event.stop_event()`；
- **优化主动唤醒提示词尾注与日志**（[proactive_engine.py](proactive_engine.py)）：
  - 在请求末尾提醒模型严禁输出 `Task complete` / `Done` 等英文状态词（位于请求尾部，不影响 KV Cache），并在记录主动日志时将空收尾状态词替换为可读说明。

---

## [v2.17.3] - 2026-12-18
### ⚡ 保护主动唤醒前缀缓存：停止动态删减 `send_message_to_user` 工具定义
- **彻底保持主动唤醒与普通对话工具前缀一致**（[main.py](main.py)）：
  - 移除 `@filter.on_llm_request` 中主动唤醒轮次临时剔除 `send_message_to_user` 的 `_strip_proactive_blocked_tools()` 逻辑，避免「工具定义」前缀发生变化导致整段历史对话 KV Cache 失活重算；
  - 防重复发消息继续由 [proactive_engine.py](proactive_engine.py) 主动唤醒提示词末尾的强约束保障（位于请求尾部，不影响前缀缓存）。

---

## [v2.17.2] - 2026-12-17
### 🔧 修复空工具容器对象与文本引用导致辅助请求过滤漏判
- **加固 `_is_auxiliary_llm_request()` 判定精度**（[main.py](main.py)）：
  - **修复空 `FuncCallHolder` 漏判**：`_has_non_empty_func_tool()` 优先校验 `.empty()`、`.func_list`、`.tools`、`.get_func_desc_openai_style()` 与 `__len__`，未知空对象默认回退 `False`，彻底解决 `bool(empty_holder)` 恒为 `True` 导致三空判定失效的问题；
  - **修正优先级与前缀白名单**：将 `event.get_result()` 非空拦截（条件 A）移至最高优先级，且主动唤醒白名单严格改为 `req.prompt.lstrip().startswith(...)`，防止其他插件在提示词中引用 `[主动唤醒指令...` 原话时绕过拦截；
  - **过滤空白占位历史**：新增 `_has_non_empty_contexts()`，不再把仅含空文本的占位上下文误算为有效对话历史；
  - **边界放行诊断日志**：当非三满条件被放行时输出精简 `logger.info` 诊断字段，方便对照 AstrBot 实际 `ProviderRequest` 结构继续精确调优。

---

## [v2.17.1] - 2026-12-17
### 🛡️ 过滤插件辅助/后处理副模型请求，消除无感看板误注入
- **新增 `_is_auxiliary_llm_request()` 精准拦截逻辑**（[main.py](main.py)）：
  - 当其他插件（如表情包插件在结果装饰阶段压缩关键词）复用当前会话 `event` 触发 `on_llm_request` 时，若检测到 `event` 已产出回复内容（`result` 非空），或 `req` 属于无系统提示、无对话历史且无工具挂载的裸辅助调用，自动跳过 `[实时状态看板]` 注入，彻底省去每轮多余的上下文 Token 消耗；
  - 严格通过 `req.prompt` 中的主动唤醒标记做白名单放行，并保留工具循环第 2+ 轮放行，确保正常私聊与主动唤醒陪伴 100% 正常注入看板。

---

## [v2.17.0] - 2026-12-15
### ⚡ 面向 DeepSeek-V4.1-Flash-1214 的工具瘦身、返回压缩与并发锁加固
- **4 工具 37 参数收敛为 2 个正交极简多态工具**（[main.py](main.py)、[schedule_manager.py](schedule_manager.py)）：
  - 注册带明确业务前缀与跨插件边界说明的 `mindful_planner`（4 参数：`action, target, when, note`）与 `mindful_course`（5 参数：`action, course, date, to_date, detail`），总 Schema Token 压缩超 60%；
  - 将低频管理操作（固定课表永久增删改、多课表切换新建、`query(all)` 全量导出）下沉至侧边栏 WebUI 与 `/课表` 指令（`/课表 全部`、`/备忘`、WebUI 路由及 `on_llm_request` 无感看板/防重发机制均零副作用完整保留）。
- **极致压缩 Tool Result 与强容错解析**（[schedule_manager.py](schedule_manager.py)）：
  - 新增 `format_llm_query` 与多态入口 `handle_llm_planner` / `handle_llm_course`：查询默认最多 5 条紧凑单行（周课表按天单行聚合），剥离内部 UUID 与客套废话；
  - 写操作统一返回 `OK | 动作 ...` 极简确认行，并自动清洗前导 `#`、多余空格与口语时间/全半角符号，缺参或重名冲突时返回极简纠错/消歧提示。
- **并发调用安全（Lost Update 防护）**（[main.py](main.py)）：
  - 写工具统一通过 `async with self.storage.async_lock():` 串行化并叠加 `storage._lock` 保护，彻底防止 `1214` 同轮并发多次调用导致的文件读写竞态覆盖。

---

## [v2.16.3] - 2026-12-14
### ✨ 优化课程编辑弹窗单次快捷操作分区与底栏全宽对齐
- **语义分层排版（方案 A）**（[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)、[style.css](views/schedule-manager/style.css)）：
  - 将「🚫 仅本日请假/停课 / ↩️ 恢复本周上课」与「🔄 临时调课」上移为教学周次下方的轻量单次快捷操作条（标注“仅影响本周单次，不改整学期课表”），与整学期表单提交解耦；
  - 弹窗最底部 `.modal-footer` 回归干净的三按钮单行（左：`🗑️ 删除课程`，右：`取消` + `💾 保存课程`）；
  - 移除 `.modal-footer` 冲突的 `max-width: 100%`，让所有 `.modal-body > .modal-footer` 严丝合缝贴满弹窗左、右、底三边圆角，彻底消除右侧 40px 白边缺口。

---

## [v2.16.2] - 2026-12-14
### 🎨 修复课程编辑弹窗底部按钮栏溢出挤出边界问题
- **重构课程弹窗底部双组自适应按钮栏**（[index.html](views/schedule-manager/index.html)、[style.css](views/schedule-manager/style.css)）：
  - 为所有 `.modal-footer` 启用全局 `flex-wrap: wrap` 与全宽贴边布局，防止多按钮在桌面/侧边栏窄窗口内横向溢出；
  - 将 `#courseModal` 的底部按钮拆分为左侧次要操作组（删除/恢复/停课/修改调课）与右侧主操作组（取消/保存课程），窄屏或 5 按钮共存时自动自然折行，不再把「🗑️ 删除课程」挤出弹窗左侧。

---

## [v2.16.1] - 2026-12-11
### 🧹 剔除 Rerank 重排序模型与未启用配置模板对决策模型列表的污染
- **彻底过滤 `rerank` 重排序提供商**（[proactive_engine.py](proactive_engine.py)）：
  - 移除 `get_all_rerank_providers` 扫描，不再将重排序（`rerank` / `vllm_rerank`）模型归类为决策模型，并将 `"rerank"` 加入非对话非决策类型黑名单；
- **跳过未启用的提供商模板**（[proactive_engine.py](proactive_engine.py)）：
  - `_scan_astrbot_cmd_config_providers()` 严格跳过 `enable: false` 与未填写凭据的占位项，确保下拉列表只展示用户真实已配置的模型。

---

## [v2.16.0] - 2026-12-11
### 🧠 决策模型全面接入 AstrBot 原生通道，移除冗余「通信协议」设置
- **优先直连 AstrBot 原生决策与大模型通道**（[proactive_engine.py](proactive_engine.py)）：
  - **原生决策模型 (`context.decision.ask`)**：自动扫描并接入 AstrBot v4.29.4+ 原生决策提供商（如 `custom_decision` / TypeSafe Jev / Gemini Decisions 等），通过 `DecisionBooleanQuestion`、`DecisionChoiceQuestion`、`DecisionScoreQuestion` 原生调用，无需插件自己抠 Key 或拼接 `/v1/systemone` URL；若当前 AstrBot 版本未提供 `context.decision` 或调用异常且配有 HTTP 凭证时自动回退兼容模式；
  - **原生大语言模型 (`context.llm_generate`)**：选择 AstrBot 已配好的大语言模型（如 Anthropic Claude、Gemini、DeepSeek、OpenAI）时，直接通过 `context.llm_generate(chat_provider_id=...)` 原生调用，自动继承 Anthropic `/v1/messages`、Gemini 原生格式、代理及多 Key 轮换，不再强拼 `/chat/completions`。
- **简化侧边栏「⚙️ 设置」界面**（[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)）：
  - **移除冗余的「通信协议」下拉框**，选中模型来源即自动匹配原生协议；
  - 将「独立手动直配 API Base / Key / 模型名」收折为高级折叠面板（仅在未于 AstrBot 配置提供商或选为手动直配时展开），界面更清爽。

---

## [v2.15.3] - 2026-12-10
### 🔧 修复 AstrBot v4.30.4 依赖核对与自动安装不触发的问题
- **移除 `requirements.txt` 声明依赖的静默导入兜底**（[schedule_manager.py](schedule_manager.py)、[proactive_engine.py](proactive_engine.py)）：
  - 将 `icalendar`、`dateutil`、`aiohttp` 改为顶层直接导入，不再用 `try ... except ImportError` 吞掉异常；
  - 修复 AstrBot v4.30.4 加载插件后校验 `requirements.txt` 时因未抛出 `ModuleNotFoundError` 导致未自动安装 `icalendar` 并报红字错误（`star.star_manager:658`）的问题。

---

## [v2.15.2] - 2026-12-09
### 🐛 修复对话中「请假 / 停课 / 恢复停课」名称匹配与状态回显问题
- **消除全半角括号/空格导致的课程匹配失败**（[schedule_manager.py](schedule_manager.py)）：
  - 新增统一 `_normalize_name_key()`，在 `_find_courses()`、`cancel_course()`、`_cancel_matches_course()` 与 `restore_cancelled_course_flexible()` 中统一全半角括号与空白（使 `大学英语(三)` 与 `大学英语（三）` 完全互通），彻底解决面板已显示已请假但聊天 `restore_cancel` 报未找到的问题；
  - `restore_cancelled_course_flexible()` 未命中时会在提示里附带当天实际停课/请假记录方便定位。
- **区分「已请假 / 放假 / 已停课」反馈文案与实时看板**（[schedule_manager.py](schedule_manager.py)、[main.py](main.py)）：
  - 统一 `_classify_cancel_status()`，`cancel_course()`、`/课表` 与 `query_schedule` 返回结果、周课表摘要及 `[实时状态看板]` 均准确区分显示 `已请假`、`已停课` 与请假备注，不再误写死为「停课」导致 AI 误判请假未生效；
  - 同一节课已标普通停课后，支持通过 `action="leave"` 或新备注（如 `请假`）就地更新为已请假；
  - [app.js](views/schedule-manager/app.js) 优化停课行右侧文案展示，消除 `已请假 (请假 (测试) )` 的重复括号。

---

## [v2.15.1] - 2026-12-09
### 💬 v2.15.0 全功能正式打通对话 AI 工具链（零 JSON 手拼、低 Token 增量）
- **`manage_course` 补全日常高频课表对话动作（0 新增参数）**（[main.py](main.py)、[schedule_manager.py](schedule_manager.py)）：
  - **仅今日改教室/备注防呆打通**：`update_course` 新增 `today_only=True` 分支（并兼容 `toggle_remind` 顺带传入的教室/备注），仅写入当日临时覆盖，彻底避免聊天说“今天高数换教室”误改固定课表；支持传 `清空/清除/恢复` 撤回当日覆盖；
  - **整天/连续假期停课 & 一键恢复**：扩充 `cancel_course` 全天放假关键词并新增 `cancel_day_courses`、`restore_cancel`（支持按课名、假期组 ID、整天/日期区间恢复停课，且全天恢复会自动跳过带有配套补课的调课对，防止误拆调课）。
- **`manage_event_or_memo` 打通重要 DDL 倒计时与备忘置顶（仅增 2 个扁平参数）**（[main.py](main.py)、[schedule_manager.py](schedule_manager.py)）：
  - 新增扁平参数 `is_important` 与 `remind_days_before`（0~30 天），支持在聊天创建或修改日程时直接标记 `⭐ 重要 DDL` 与提前 N 天硬提醒（传入 `remind_days_before > 0` 时未显式指定 `is_important` 将自动设为重要）；
  - 新增 `pin_memo` / `unpin_memo` / `toggle_pin_memo` 动作，`add_memo` 也支持通过 `is_important=True` 创建并直接置顶。

---

## [v2.15.0] - 2026-12-08
### 🏖️ 放假整天停课、考试 DDL 倒计时、仅今日改教室/备注与备忘置顶等 5 项高频体验升级
- **#1 放假整天/连续假期停课 + 单节快捷请假与一键恢复**（[schedule_manager.py](schedule_manager.py)、[main.py](main.py)、[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)）：
  - 在「☀️ 今日」顶栏与「📅 课表 → 课表工具」新增 **「🏖️ 放假停课」**，支持单日或连续假期区间（最多 31 天）预览并一键批量停课，完全不改动固定课表；
  - 在「☀️ 今日」课程卡片、周课表课程详情弹窗及网格停课卡片上新增 **「🚫 请假」** 与 **「↩️ 恢复」** 快捷按钮，支持对放假期间的某一节课单独恢复正常上课；
  - 聊天中调用 `manage_course(action="cancel_course")` 时，不传课名或传“全天/放假”可自动对整天或 `date_str~to_date` 假期区间停课（零新增工具参数）。
- **#2 重要考试 / DDL 倒计时与按天提前提醒**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)、[proactive_engine.py](proactive_engine.py)、[app.js](views/schedule-manager/app.js)）：
  - 单次日程新增 `is_important`（⭐ 重要/DDL）与 `remind_days_before`（提前 0~30 天），「☀️ 今日」顶部自动展示紧迫倒计时条（`≤2 天`高亮），无感看板与决策卡同步携带最近 DDL 倒计时；
  - 轨道 A 硬提醒每日 09:00 后（非免打扰/非静音日）自动在提前 N 天与提前 1 天各触发一次 DDL 提醒（24 小时去重不刷屏）。
- **#3 仅今日临时修改课程教室与备注**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)、[proactive_engine.py](proactive_engine.py)、[app.js](views/schedule-manager/app.js)）：
  - 「☀️ 今日」课程行新增 **「📍 改教室/备注」**，仅覆盖当天的上课地点与当日课程备注（如随堂小测/带实验报告），自动同步到课前闹钟文案与 AI 看板，不影响整学期模板。
- **#6 单次日程提前完成记录实际完成时间**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)）：
  - 标记单次日程完成时同步写入 `completed_at`，未到原定结束时间前提前点完成时，`minutes_since_end` 按实际完成时刻计算，轨道 B 即刻识别为「刚结束」鲜活事件。
- **#7 备忘录置顶与 AI 优先级提升**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)、[main.py](main.py)、[app.js](views/schedule-manager/app.js)）：
  - 新增 `MemoItem.pinned`，支持在「☀️ 今日」与「随手备忘录」一键置顶/取消置顶，置顶备忘始终排在最前并以 `📌` 标记优先注入 AI 状态看板与决策卡。

---

## [v2.14.1] - 2026-12-08
### ✂️ 对话工具 Schema 瘦身（4 领域全扁平参数，省约 55%+ Token 且兼顾 Flash 模型准确率）
- **移除低频 `manage_reminder_settings` 工具**（[main.py](main.py)）：
  - 13 个提醒与免打扰偏好统一保留在侧边栏「⚙️ 设置」可视化修改（支持热生效），不再每轮聊天向大模型注入配置工具 Schema；
- **4 个核心 `@llm_tool` 精简文档与低频参数（零 JSON 手拼）**（[main.py](main.py)）：
  - 保留 `query_schedule`、`manage_event_or_memo`、`manage_daily_task`、`manage_course` 四个互斥全扁平强类型工具，移除 `profile_name`、`checklist`、`weeks`、`from_week`、`teacher` 等聊天极少传参字段，并将所有参数说明压缩为「语义 + 枚举/格式」短句；
  - 后端完整保留所有动词别名兼容、提前下课、调课与斜杠指令能力。

---

## [v2.14.0] - 2026-12-08
### ✅ 新增「今日提前下课 / 提前结束课程」全链路支持
- **侧边栏一键提前下课 + 防误点撤销**（[views/schedule-manager/app.js](views/schedule-manager/app.js)）：
  - 在「☀️ 今日」时间轴中，为当天的固定课程与调入补课增加 **「✓ 提前下课 / ✓ 提前结束」** 按钮；
  - 点击后仅针对当天写入 `ended_at` 覆盖，立即归入底部 **「✅ 今日已完成清单」** 并显示如 `15:05 提前下课`，绝不改动整学期固定课表；误点时可在已完成清单内点击 **「↩️ 撤销」** 恢复；
- **全链路状态实时同步**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)、[proactive_engine.py](proactive_engine.py)、[main.py](main.py)）：
  - 标为提前下课后，立刻解除 `get_ongoing_busy_item()` 上课忙碌暂停保护、跳过该节剩余硬闹钟、刷新 `[实时状态看板]` 为 `HH:MM提前下课`，并按实际下课时间计算 `minutes_since_end` 供轨道 B 判别鲜活课后关心；
  - `manage_course` 对话工具同步支持 `end_course_early` 与 `undo_end_course_early`（若仅有一节正在进行中的课，甚至可省略课程名自动命中）。

---

## [v2.13.2] - 2026-12-08
### 🔧 修复提供商扫描误入非对话源及核心 `was not found` 警告
- **过滤非对话/非决策模型提供商**（[proactive_engine.py](proactive_engine.py)）：
  - 不再调用 `get_all_embedding_providers()`，并在运行时扫描与 `cmd_config.json` 扫描中统一过滤 `embedding`、`speech_to_text`、`text_to_speech`、`stt`、`tts` 等非对话源，避免 `openai_embedding`、`mimo_stt`、`fishaudio_tts` 混入设置页「模型来源」下拉框；
- **消除 `get_provider_by_id()` 冗余回退与冷启动抢跑警告**（[proactive_engine.py](proactive_engine.py)）：
  - `_collect_runtime_providers()` 支持自动从 `cmd_config` / `provider_sources` 补齐运行时提供商缺失的 `api_base`/`api_key`/`model`（适配 AstrBot v4.30+ 基于 `provider_sources` 的模型配置）；
  - 移除 `resolve_jev_endpoint()` 中容易触发 AstrBot 核心 `Provider ... was not found` 警告的 `context.get_provider_by_id()` 兜底调用，改为直接从 `cmd_config` 配置源精准匹配；
  - 主动提醒巡检循环 `_loop()` 新增 `STARTUP_DELAY_SECONDS = 8` 冷启动缓冲，等待核心 Provider 初始化就绪后再开始首次巡检。

---

## [v2.13.1] - 2026-12-08
### 🛡️ 修复官方 Agent 工作流主动唤醒重复发送两次消息的问题
- **双保险防重发机制**（[proactive_engine.py](proactive_engine.py)、[main.py](main.py)）：
  - **唤醒指令约束**：在 `ProactiveEngine._wake_via_agent_turn()` 中明确告知模型最终回复会自动送达对方，严禁额外调用 `send_message_to_user` 等发消息工具，避免先调工具发送一遍、结束思考时又走分段管线再发一遍；
  - **请求级临时工具剔除**：新增 `ProactiveEngine._active_agent_turn_umos` 活跃轮次追踪与 `SchedulePlugin._strip_proactive_blocked_tools()`，在 `@filter.on_llm_request()` 中识别当前属于本插件的主动唤醒轮次（含多轮工具循环第 2+ 轮）后，浅拷贝 `req.func_tool` 并仅在该次请求内临时移除 `send_message_to_user`（不污染全局共享工具集，也不误伤用户正常回复）。

---

## [v2.13.0] - 2026-12-07
### 🛡️ 安全性、可靠性、防话痨上限与全异步架构全面加固
- **5 项关键可靠性与隐私修复**：
  - **无感状态看板隐私隔离**（[main.py](main.py)）：`inject_context_banner()` 新增 `_is_banner_allowed_for_context()`，已锁定 `pinned_umo` 时仅向该会话注入看板，未锁定时仅向私聊注入，彻底杜绝群聊或他人私聊泄露个人课表与备忘；
  - **跨零点闹钟 TTL 去重**（[storage.py](storage.py)、[proactive_engine.py](proactive_engine.py)）：新增 24 小时时间戳去重表 `triggered_key_ts`，解决 `23:57` 触发的跨零点闹钟在 `00:00` 后因日期翻篇被清空而重复响铃的问题；
  - **试测 HTTP Session 清理**（[main.py](main.py)）：主动引擎未开启时执行判别试测或测试唤醒后，`finally` 自动调用 `await engine.stop()` 释放 `aiohttp.ClientSession`；
  - **删课自动清理孤儿调课记录**（[storage.py](storage.py)、[main.py](main.py)、[app.js](views/schedule-manager/app.js)）：`delete_course()` / `delete_courses_by_ids()` / `clear_all_courses()` 自动清除关联的 `cancel_course` 与 `makeup_course` 并实时回传前端；
  - **调入补课闹钟精准语义**：轨道 A 课程闹钟对 `is_rescheduled=True` 的补课自动改用「调课补课准点提醒」并携带原上课日期与调课备注。
- **4 项高频体验升级**：
  - **中文星期防“回到过去”**（[schedule_manager.py](schedule_manager.py)）：`resolve_date_str(..., prefer_future=True)` 在新增日程、改期与调课目标日下，当输入“周一”等无前缀星期且当天已过本周对应日期时自动顺延至下周（明确“本周 X / 下周 X”仍严格按对应周解析）；
  - **非阻塞调课冲突预警**：`reschedule_course()`、`update_reschedule()`、`move_day_courses(dry_run=True)` 与侧边栏调课弹窗实时检测目标日期节次重叠并给出醒目提醒（仍允许保存）；
  - **每日轨道 B 主动搭话上限 (`max_daily_proactive`)**：支持在「⚙️ 设置」或聊天工具中设置 `0~20` 次/天（`0` 为不限），仅限制主动闲聊，绝不影响轨道 A 硬闹钟；
  - **全部 Web API 全面异步化**：将 `api_day_overview`、`api_day_mute`、`api_course_toggle`、`api_schedule_toggle`、`api_memos_manage`、`api_daily_tasks_manage`、`api_profiles_manage`、`api_config_save`、`api_course_save`、`api_course_delete`、`api_events_list`、`api_events_save`、`api_trash_manage` 全部磁盘 I/O 迁入 `asyncio.to_thread()`。

---

## [v2.12.1] - 2026-12-07
### 🐛 修复调课弹窗隔离与 7 项全链路边界漏洞
- **调入补课专属编辑弹窗（彻底隔离固定课表模板）**（[schedule_manager.py](schedule_manager.py)、[main.py](main.py)、[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)）：
  - 新增 `ScheduleManager.update_reschedule()` 与 `POST /course/reschedule` (`action="update"`)，支持就地二次修改已调入课程的日期、节次、教室、备注、闹钟开关及提前分钟数，并自动同步原日期停课去向与清理旧日期临时覆盖；
  - 点击周课表「🔄 调入补课」卡片改为打开 **「🔄 编辑本次调课（仅影响本次）」** 模式，真实显示调入后的教室与节次并自带 **「↩️ 撤销本次调课」**，彻底避免误改整学期固定课表；
  - 点击已调出原位置卡片时隐藏「🔄 临时调课」按钮，改为顶部提示 + **「🔄 修改本次调课」**。
- **修复后端与导出 5 项边界漏洞**：
  - **原日期排课校验**：`reschedule_course()` 严格校验原日期星期与教学周次确实存在该课，并拦截无实质变动的原位调课；
  - **同日同名多时段精准匹配**：新增 `_cancel_matches_course()` 并同步修复前端网格与 `.ics` 导出，有 `target_course_id` 时严格按 ID 匹配，不再误停同一天另一节同名课；
  - **`/课表 本周` / `下周` 叠加调课**：`format_week_schedule_summary()` 同步叠加当周停课/调出与 `[调课]` 补课条目；
  - **`.ics` 导出补全调入补课**：`export_ics_content()` 同步导出 `makeup_course` 为 `[调课]` 日历事件；
  - **交互与刷新细节**：切换起始节次自动按原课时跨度联动结束节次、默认目标日期顺延 +1 天、回收站恢复后同步刷新周课表网格 (`renderScheduleGrid()`)。

---

## [v2.12.0] - 2026-12-07
### 🔄 智能调课系统：「一键调课 + 一句话调课」全链路落地
- **原生联动调课模型 (`makeup_course` + `reschedule_group_id`)**（[storage.py](storage.py)、[schedule_manager.py](schedule_manager.py)）：
  - `ScheduleEvent` 新增 `reschedule_group_id` / `origin_date` / `target_date` / `start_period` / `end_period` / `teacher` / `color` 字段，完全向后兼容旧数据；
  - 调入课程在「☀️ 今日」、轨道 A 30 秒闹钟、上课忙碌暂停及课后鲜活事件中均按正式课程处理，并支持「仅今日」开关与提前分钟覆盖；
  - 删除或撤销联动组中的任意一端时自动连带清理整组记录并聚合暂存回收站（`kind="reschedule_group"`），支持在回收站整组一键恢复。
- **三大调课能力 + 对话工具直接触发**（[schedule_manager.py](schedule_manager.py)、[main.py](main.py)）：
  - `reschedule_course`（单节临时调课）：如 *“把这周五的高数临时调到下周一第 1-2 节”*；
  - `move_day_courses`（整天调课 / 调休）：支持 `move`（仅搬运）、`replace`（覆盖目标日原课）、`swap`（两天互换）与 `dry_run` 预览；
  - `update_course`（永久改课）：支持对话直接修改上课星期/节次/教室/周次，传入 `from_week` 时自动拆分周次保留前半学期历史记录；
  - `undo_reschedule`（一键撤销）：支持按组 ID、任意一端事件 ID 或课程名称撤回。
- **侧边栏「📅 课表」可视化调课与周网格联动**（[index.html](views/schedule-manager/index.html)、[app.js](views/schedule-manager/app.js)、[style.css](views/schedule-manager/style.css)）：
  - 点击周课表任意课程卡弹窗即可点 **「🔄 临时调课」**（自动预填该周实际日期与原节次）；「⋯ 课表工具 ▾」新增 **「📆 整天调课 / 节假日调休」**（支持受影响课程实时预览）；
  - 周课表网格直接叠加显示 `↪️ 已调至 MM/DD` 虚线卡与 `🔄 由 MM/DD 调入` 补课卡，卡片右下角自带 **「↩️ 撤销」** 按钮；日程列表筛选「停课 / 调课」同步归类展示。

---

## [v2.11.1] - 2026-12-06
### 🧠 通用/推理语言模型结构化意愿分与防截断升级
- **解决推理模型输出截断导致必判暂不打扰的问题**（[proactive_engine.py](proactive_engine.py)）：
  - 将 `_call_openai_judge()` 的 `max_tokens` 从 `280` 提升至 `2048`，为带思考链的推理模型（如 `mimo-v2.6-pro` 等）留足思维与完整 JSON 空间；
  - `_parse_jev_json()` 先行剥离 `<think>...</think>` / `<thought>...</thought>` 干扰内容，并在 `finish_reason == "length"`、空内容耗尽 `reasoning_content` 或未闭合 JSON 时显式标记 `parse_error` / `truncated`，不再静默伪装成正常「暂不打扰」。
- **语言模型通道（`openai_chat`）接入 `jev_threshold` 统一阈值与 `topic_category` 枚举**：
  - 升级 `_openai_judge_system_prompt()`，明确澄清 `【眼下鲜活的事件】为无` 仅表示无已录入课表/日程（周末与空闲日属常态，非禁聊指令），给出 `0.00~1.00` 意愿分标尺，要求输出 `willingness` 与标准 `topic_category`（含 `dnd_*` 勿扰一票否决）；
  - `_parse_jev_json()` 统一按 `(willingness >= threshold) and (not is_dnd)` 裁决（保留旧式纯布尔回退兼容），让设置页 **「触发阈值」** 对普通语言模型同样生效。
- **侧边栏判别试测与评估日志按协议区分展示**（[app.js](views/schedule-manager/app.js)、[index.html](views/schedule-manager/index.html)）：
  - 试测卡片与评估日志对 `openai_chat` 展示 **「意愿分 (LLM)」**，对 `systemone` 保留 **「概率 (noul)」**；遇到截断或解析异常时以 `⚠️` 醒目标识。

---

## [v2.11.0] - 2026-12-05
### 🧠 类人化决策重构：三桶时间快照 + 单一决策权 + 防连环轰炸
- **修复过点自动完结日程丢失结束时间差 Bug**（[schedule_manager.py](schedule_manager.py)）：
  - 统一无 `end_time` 单次日程默认持续 `60` 分钟，且日程自动标为 `done`（`[已完成]`）后仍完整保留当天真实 `minutes_since_end` 与 `effective_end_time`，彻底解决健身/日程刚结束 18 分钟却被误判为无结束时间差的漏报问题。
- **重构「带时间流逝感的三桶上下文快照」**（[proactive_engine.py](proactive_engine.py)）：
  - 上下文卡片改为直观分桶结构：`【此刻状态】`（含精确 `X 小时 Y 分钟` 沉默时长与对话收尾状态）、`【眼下鲜活的事件】`（窗口内刚结束且课后尚未互动/未关怀的事项）、`【今天更早结束的事（已过寒暄时效，仅作背景记忆）】`、`【今日后续安排】`、`【每日任务打卡与备忘录】` 与 `【最近真实对话】`，模型无需自己心算时间减法即可像真人一样判断。
- **确立单一决策权 + 单事件已关怀去重**：
  - 彻底删除模型裁决后的 `just_finished` 事后硬拦截，消除“模型想发、代码强拦”的左右脑互搏；同时在事件触发主动关怀后记录当天 `care:` 去重标记，确保同一场课/日程只自然问候一次。
- **前置防连环轰炸冷却 + 双协议各自升级**：
  - 上一条为 AI 主动发起且用户尚未回复时，自动采用加长冷却 `max(常规冷却 × 3, 4 小时)` 防追问轰炸；
  - `/v1/systemone`（`d3-turbo` / `Kev-4B`）对齐三桶语义并新增 `unfinished_thread`（承接未完对话尾巴/情绪）；
  - `/chat/completions` 升级为通用伴侣第一人称视角，先输出 `fresh_event_check` 与 `inner_thought` 再拍板 `should_send`，并在 [app.js](views/schedule-manager/app.js) 试测卡/评估日志详情与唤醒上下文中展示与传递 `inner_thought`。

---

## [v2.10.2] - 2026-12-05
### 🧹 彻底修复多步工具链下后台指令回复漏网 & 扩宽历史扫描深度
- **修复多步工具调用导致的后台回执残留**：
  - 修复 `_load_recent_dialogue()` 与经典唤醒历史清洗中，遇到 `【后台定期日记整理】` 等多步工具调用时，首帧空 `assistant(tool_calls)` 提前清零 `skip_next_cron_assistant` 导致最终总结文字漏进状态卡的问题，现持续拦截直到下一条真实 `user` 消息出现。
- **扩宽底层扫描窗口与评估日志状态卡快照上限**：
  - 将 `_load_recent_dialogue()` 底层扫描深度从 `max_messages * 4` 放宽至 `max(400, max_messages * 16)`（经典唤醒 `60` → `240`），避免多轮工具调用帧稀释掉真实的聊天轮次（如设定 12 轮却只扫出 9 轮）；评估日志 `status_card` 快照上限放宽至 `4000` 字符。
- **判别试测卡片时机分精度优化**：
  - 将「时机分」格式化为最多 2 位小数，界面更清爽。

---

## [v2.10.1] - 2026-12-05
### 🎛️ 自定义决策模型对话轮数 + 过滤后台插件指令污染
- **设置页开放自定义携带对话轮数 (`jev_context_turns`)**：
  - 在 [storage.py](storage.py)、[main.py](main.py) 与设置页「🧠 决策模型」新增 **`决策携带对话轮数（1~20 轮）`**（默认 `4` 轮，热生效保存至 `settings.json`），可按需扩大或精简发给决策模型的最近聊天上下文，折叠状态卡标题同步展示 `已读取 X 条近期对话 / 上限 N 轮`。
- **过滤后台定时插件指令消息，还原干净聊天记录**：
  - 在 [proactive_engine.py](proactive_engine.py) 新增 `_BACKGROUND_TASK_USER_RE`，清洗掉其他插件以 `user` 身份注入的 `【后台定期日记整理】` 等调度指令及其紧随的 `assistant` 回执，避免占用对话轮数配额与干扰沉默时长判断。
- **优化周末/空闲 `casual_checkin` 描述（保留安全刹车）**：
  - 明确允许周末或无日程空闲时段在沉默足够久后自然承接近期日常话题（天气、饮食、休息、计划等），同时保留 `dnd_no_topic` 一票否决防止话痨。

---

## [v2.10.0] - 2026-12-05
### 🧩 面向轻量模型的 5 领域精简工具架构升级（大幅提升填参与选工具准确率）
- **将原 23 参超级工具拆分为 5 个边界互斥、强类型的领域 `@llm_tool`**（[main.py](main.py)）：
  1. `query_schedule`：只读查询课表/日程/周期任务/备忘/完整总表（仅 2 参）。
  2. `manage_event_or_memo`：单次定时日程（含新增/更新/标记完成/删除）与随手备忘录。
  3. `manage_daily_task`：周期重复任务与每日习惯打卡（支持 `daily` / `interval` / `weekdays`、详细要求与子清单）。
  4. `manage_course`：固定课表专属（单课提醒开关、`today_only` 仅今日隔离、停课、增删课程、切换/新建档案）。
  5. `manage_reminder_settings`：提醒与免打扰偏好设置——**彻底移除手写 `settings_json` 嵌套字符串**，全部改用原生平铺强类型参数，并直接热生效至 `settings.json`。
- **后端高容错与智能自动推导**（[schedule_manager.py](schedule_manager.py)）：
  - `handle_llm_action()` 新增 `complete_schedule` 支持与常见动词别名映射（如 `done` / `finish` / `check` / `checkin` / `remove` / `toggle`）。
  - 新增周期自动推导：传入 `repeat_weekdays` 时自动推导 `repeat_type="weekdays"`；传入 `interval_days > 1` 时自动推导 `repeat_type="interval"`；`description` 为空时自动用 `note` 兜底。

---

## [v2.9.6] - 2026-12-04
### 🎯 智能「刚结束」防误判三层联动 + 决策模型自定义超时
- **三层联动彻底解决下课久后与刚聊过仍误判 `just_finished`**：
  1. **动态窗口自适应**：在 [proactive_engine.py](proactive_engine.py) 新增 `_compute_just_finished_window_min()`，按 `min(60, max(35, 巡检周期 + 15))` 动态收敛「刚结束」黄金窗口（如 15 分钟巡检对应 35 分钟、30 分钟对应 45 分钟、45~60 分钟封顶 60 分钟）。
  2. **课后已聊/已问候自动消标**：状态卡在渲染课程与日程阶段时核对结束时间戳与最近交互时间（`max(last_chat_ts, last_proactive_ts)`），若下课/散会后已私聊过或已主动问候，立即降为 `[已结束]` 而不再挂 `[刚结束 XX 分钟]`。
  3. **代码级 `just_finished` 硬兜底**：`_apply_decision_guards()` 同步核对是否存在满足动态窗口且课后尚未互动的刚结束安排，否则强制拦截 `just_finished` 并注明具体拦截说明，防止旧事重提。
- **决策模型自定义请求超时 (`jev_timeout_sec`)**：
  - 在 [storage.py](storage.py)、[main.py](main.py) 与设置页「🧠 决策模型」新增 **`决策模型超时（秒，5~180）`**（默认 `25` 秒，热生效保存至 `settings.json`），同时透传至 `/v1/systemone` 与 `/v1/chat/completions` 请求并在超时时返回清晰中文提示。

---

## [v2.9.5] - 2026-12-04
### 🧪 判别试测新增「冷却拦截提示」与「完整状态卡展开」
- **真实巡检前置拦截透明化**：
  - 在 [proactive_engine.py](proactive_engine.py) 新增 `_inspect_sentinel_preflight()`，点击 **「立即测一次判别打分」** 仍保持强制调用决策模型验通接口，同时核对并展示真实后台巡检是否会被「私聊沉默冷却 / 主动搭话冷却 / 免打扰时段 / 正在上课忙碌 / 引擎与哨兵开关 / 未绑定会话」拦截，消除刚聊完天试测高分时的误解。
- **完整状态卡一键展开排查**：
  - `test_jev_decision()` 同步返回本次发给决策模型的完整 `status_card` 与读取到的近期对话条数；试测结果卡片底部新增 `<details>` 折叠面板，一键展开核对 `距上次私聊沉默时长` 与 `最近对话` 上下文。

---

## [v2.9.4] - 2026-12-03
### 🔗 修正插件仓库地址
- **修正 GitHub 仓库链接**：
  - 将 [main.py](main.py) `@register(...)` 与 [metadata.yaml](metadata.yaml) `repo` 字段中的仓库地址统一更新为 `https://github.com/731342224/astrbot_plugin_mindful_mate`。

---

## [v2.9.3] - 2026-12-03
### 📱 控制面板全面适配手机端与窄屏视图
- **三段式响应式断点 (`<= 820px` / `<= 640px` / `<= 400px`)**：
  - 顶栏导航在窄屏下自动转为 **4 栏均分分段栏**，二级子标签（`.subtabs-segmented`）与筛选胶囊（`.filter-pills`）支持平滑横向触控滑动，消除换行挤压与横向溢出。
  - 优化 `viewport-fit=cover` 与底部安全区留白（`env(safe-area-inset-bottom)`）。
- **今日时间轴、日程/任务卡片与设置项纵向重构**：
  - 清理 `index.html` 中固定内联宽度为语义化样式类（`.today-daily-time-input` / `.course-search-input` / `.course-day-filter` / `.setting-control-wide`）；手机端将时间轴卡片、日程/周期任务行、设置项与评估日志顶栏自动重排为上下堆叠结构，右侧操作按钮沉底对齐。
- **周课表网格吸顶滑动与手机端弹窗体验优化**：
  - 周课表在手机端支持平滑横向拖拽，**左侧「节次 / 时间」列 `position: sticky` 吸顶固定**且兼顾明暗主题底色遮罩，滑动查看周一至周日时始终可对照节次与上课钟点。
  - 全部模态框在手机端转为**底部抽屉式弹窗**并扩大触控热区，主要输入框采用 `16px` 字号防止 iOS Safari 聚焦自动放大。

---

## [v2.9.2] - 2026-12-02
### 🕒 AI 实时视角补全课程与日程完整起止时间 (`HH:MM-HH:MM`)
- **无感状态看板展示下课/结束时间**：
  - 修复 [schedule_manager.py](schedule_manager.py) `_format_banner_from_overview()` 此前仅显示上课/开始时间的问题，现同步拼接完整起止时间（如 `14:00-15:40 模拟电子技术`、`15:00-16:30 实验室周会`），主模型随时知晓何时下课与何时散会。
- **决策状态卡与轨道 A 闹钟同步补齐结束时间**：
  - [proactive_engine.py](proactive_engine.py) 的 `_build_jev_status_card()`（单次日程）与课前/日程准点闹钟提示同步包含 `start_time-end_time`，决策模型与闹钟提醒语气更精准。

---

## [v2.9.1] - 2026-12-02
### 🐛 修复 AstrBot v4.30.0 `metadata.yaml` ViewSpec 校验失败导致中文名与侧边栏标题回退
- **兼容 AstrBot `v4.30.0` `ViewSpec` 严格模型校验 (`extra_forbidden`)**：
  - 将 [metadata.yaml](metadata.yaml) `views[0]` 下的 `desc` 字段修正为合法字段 `description`，解决 Pydantic `Extra inputs are not permitted` 导致整份元数据回退默认的问题，恢复插件中文展示名 `心跳日程伴侣`、侧边栏标题及版本兼容性徽章。

---

## [v2.9.0] - 2026-12-02
### 🚀 双兼容主动唤醒引擎：无缝接入 AstrBot v4.30+ 官方完整 Agent 工作流 (`ctx.agent.run_turn`)
- **双兼容唤醒架构与设置页自由切换 (`wakeup_mode`)**：
  - 在「⚙️ 设置 → 🔔 提醒与偏好」与 `settings.json` 新增 **「主动唤醒执行引擎 (`wakeup_mode`)」**，支持三种策略热切换：
    1. **`auto`（默认·自动识别）**：检测到 AstrBot ≥ `v4.30` 暴露 `ctx.agent.run_turn()` 时自动走**官方完整 Agent 工作流**；旧版 AstrBot 自动平滑回退至经典直连模式（`llm_generate`）。
    2. **`agent_turn`（官方完整 Agent 工作流）**：直接唤起正式 Agent Turn（无需用户先发消息），主动推送时原生接入当前会话人格、事件溯源历史、全部 `@llm_tool` / MCP / Skills 与 Hooks，并发走同一会话串行排队且由系统自动发消息与落盘历史。
    3. **`legacy_llm`（经典直连模式）**：保留手工聚合历史 + `llm_generate` + `send_message` 的稳定轻量通道，不额外触发其他工具或插件循环。
- **零重复看板注入 + 历史清洗兼容**：
  - 走 `ctx.agent.run_turn()` 时自动复用 `@filter.on_llm_request()` 的 `mark_as_temp()` 无感看板注入，避免看板写入事件溯源历史；`_load_recent_dialogue()` 同步识别 `[主动唤醒指令...]` 触发记录，继续精确标出 `assistant(上次主动发过)` 防连发提示。
- **环境探测与测试反馈透明化**：
  - 侧边栏设置页实时显示当前 AstrBot 是否支持 `ctx.agent.run_turn()` 及当前生效引擎；「⚡ 发送测试唤醒消息」结果与评估日志同步标注实际执行引擎。

---

## [v2.8.2] - 2026-11-30
### 🧹 评估日志 100 条轻量化滚动 + 连续拦截折叠 & 日程角标计数修复
- **评估日志取消回收站，改为最近 100 条滚动上限（⭐ 收藏夹永久免疫）**：
  - 评估日志属于机器高频流水，不再搬运至独立 `jev_logs_trash.json` 回收站，也不再依赖按天清理下拉框；未收藏日志自动滚动保留最新 **100** 条（保护 `state.json` 体积与面板流畅度），已收藏日志永久保留、不占配额且免疫所有清理（「📌 日程 → 🗑️ 回收站」继续保留不变）。
- **连续同类「暂不打扰」智能折叠 (`repeat_count`)**：
  - 连续多次巡检命中同一拦截原因（如 `dnd_no_topic`、`dnd_just_chatted`、`dnd_busy` 等且未触发发送/收藏）时，不再刷屏生成重复卡片，而是原地折叠为单条并展示 **`×N 连续拦截`** 与首末时间跨度（保留最新一次的概率与上下文快照）。
- **新增一键「🧹 清暂不打扰」(`clear_skip_logs`)**：
  - 评估日志工具栏新增 **「🧹 清暂不打扰」**（复用 `/proactive/settings` 的 `action`），一键清光未收藏的拦截噪音，同时完整保留所有已推送、闹钟触发/失败与收藏日志；单条删除与清空日志直接生效。
- **修复顶栏「📌 日程」已完成仍显示数字角标**：
  - 修正 `app.js` 中 `pendingCount || state.events.length` 导致的 `0` 回退缺陷，全部单次日程完成后顶栏角标正确显示为 `0`。

---

## [v2.8.1] - 2026-11-30
### 🎨 控制面板 Apple / Linear 极简视觉升级（零后端及功能变更）
- **全新明暗设计系统与粘性毛玻璃顶栏 (`style.css`)**：
  - 建立三层表面阶梯与柔和发丝边框、弥散阴影及 `tabular-nums` 等宽数字对齐；顶栏升级为粘性毛玻璃导航，右上角主动陪伴与决策模型徽章配呼吸状态指示灯，子面板与弹窗加入轻缓过渡动效。
- **统一线性 SVG 图标体系 (`index.html`)**：
  - 为四大主导航、子页签、卡片标题与常用操作按钮换上统一的 Lucide 风格 15px 线性 SVG 图标，保持全部 DOM ID、表单结构与业务文案 100% 不变。
- **今日时间轴、周课表与评估日志可视化 (`app.js`)**：
  - **今日时间轴**：左侧新增纵向时间轨道与状态节点，进行中事项带柔光脉冲高亮并用语义色竖条区分类型。
  - **周课表网格**：弱化网格线并高亮今日列底色；课程卡升级为「淡彩磨砂底 + 左侧 3.5px 主题色条 + 深浅主题自适应高对比文字」，修复角标与课名重叠问题。
  - **评估日志流**：为带概率日志新增可视化概率刻度条（含阈值竖线与 4 位临界精度显示），并用语义色左竖条区分推送/暂不打扰/闹钟/手动测试/收藏。

---

## [v2.8.0] - 2026-11-29
### ⚡ 全链路异步化改造 + 测试冷却隔离、工具透传与闹钟补发留痕
- **全链路 `asyncio.to_thread` 异步规范化 + 60 秒 mtime 感知扫盘缓存**：
  - [proactive_engine.py](proactive_engine.py) 为跨插件配置扫描 `_scan_sibling_plugin_jev_configs` 与 `_scan_astrbot_cmd_config_providers` 增加基于文件时间戳与大小的 **60 秒内存缓存**（点击「重新扫描」或保存设置即时失效），告别每 30 秒反复扫盘。
  - 将后台 30 秒巡检维护与状态读写、`.ics`/`.json` 大课表导入导出、全量数据备份恢复、私聊活跃记录、`on_llm_request` 无感看板拼接、聊天指令与 `@llm_tool` 执行统一切换至 `await asyncio.to_thread(...)`，彻底避免磁盘与计算阻塞主事件循环。
- **「🧪 一键测试唤醒」不重置搭话冷却 + 主动发言屏蔽 `CronJob`**：
  - 手动测试唤醒不再调用 `mark_proactive_sent()`，不会把快满的沉默冷却清零重算；`_wake_and_send` 构造 `recent_40` 上下文时同步过滤 `Output your last task result below.` 与 `[CronJob]` 指令行。
- **对话工具直接支持周期任务高级参数**：
  - `manage_courses_and_schedules` 新增可选参数 `repeat_type`、`interval_days`、`repeat_weekdays`（兼容中文星期如 `"周一,周三,周五"`）、`description` 与 `checklist`（支持换行/分号分隔），对话创建或修改复杂周期习惯一步到位。
- **轨道 A 闹钟 5 分钟离线补发与失败日志留痕**：
  - 硬闹钟触发窗口由 90 秒放宽至 **300 秒（5 分钟）**（配合 `mark_triggered` 防重绝不重复），重启或短暂网络波动后自动补发；发送失败时不标已完成并写入 `❌ 闹钟推送失败` 评估日志以便排查。
- **全量备份覆盖「⭐ 收藏夹日志」**：
  - `export_full_backup` 同步导出 `starred_jev_logs`，`import_full_backup` 按 `id` 无损合并回 `jev_logs` 并保留收藏标记。

---

## [v2.7.9] - 2026-11-28
### ✅ 单次日程到期自动完结、决策模型通用化与设置页实时比对
- **单次日程过结束时间自动标为已完成 (`auto_complete_ended_schedules`)**：
  - 30 秒后台巡检与加载列表时自动将已过结束时间（`end_time`，仅填 `start_time` 按 +60 分钟、全天日程按过午夜次日）的单次日程标为 `done=True`，保持「☀️ 今日」与「📌 日程」完全同步。
  - 在 `ScheduleEvent` 新增 `reopened` 保护标记：手动点击「恢复待办」后不会被自动翻回已完成；使用「✏️ 编辑」将时间修改到未来时自动重置 `done=False` / `reopened=False`。
- **专用决策模型统一走 `/v1/systemone` 与界面去厂商化**：
  - `_decide_protocol()` 在 `auto` 模式下直接依据角色（`is_decision_model`）决定协议，所有专用决策模型（无论模型名称或接口域名如何命名）一律走原生 `/v1/systemone`。
  - 移除「TypeSafe Jev」「硅基流动 Kev-4B」写死预设按钮，将「🔍 重新扫描」上移至卡片右上角，并将侧边栏各处提示统一改称通用「决策模型」。
- **修复设置页「改回原值仍显示未保存」**：
  - 放弃单向标脏逻辑，改为每次渲染或保存后记录表单基线并通过 `syncSettingsDirtyState()` 实时对比当前全部输入，改回原值时「● 有未保存修改」自动消失；同时在顶部操作栏新增 **`↺ 还原`** 按钮方便一键撤销编辑。

---

## [v2.7.8] - 2026-11-28
### ⭐ 评估日志收藏夹与独立日志回收站
- **评估日志 ⭐ 收藏夹（防过期与防清空保护）**：
  - 每条评估日志右侧支持点击 `☆ / ⭐` 加入或移出收藏夹，顶部筛选栏新增 **`⭐ 收藏夹 (N)`** 视图。
  - 已收藏日志带有醒目金色标识，并从底层永久免疫 **按天自动过期清理**、`🧪 清测试` 与 `🧹 清空日志`。
- **评估日志独立回收站（`jev_logs_trash.json`）**：
  - 与「📌 日程 → 🗑️ 回收站」物理隔离，互不干扰；在评估日志筛选栏最右侧新增 **`🗑️ 回收站 (N)`**（支持沿用底部分页器与展开查看详情/快照）。
  - 手动单条删除、`🧪 清测试` 与 `🧹 清空日志` 均先暂存至日志回收站保留 **7 天**（最多保留 `300` 条），支持单条 **`↩️ 恢复`**、**`↩️ 全部恢复`**、彻底删与二次确认 **`🔥 清空回收站`**；按天自动过期清理保持直接清除，避免重复占位。

---

## [v2.7.7] - 2026-11-28
### 🧹 `CronJob` 上下文过滤、临界概率精度修复与评估日志分页
- **过滤 AstrBot 内置 `CronJob` 系统记录**：`_load_recent_dialogue()` 自动跳过 `Output your last task result below.` 与 `[CronJob]` 开头的定时任务日志，并将历史扫描回溯深度由 `3×` 扩大至 `6×`，防止后台定时任务挤占最近真实对话槽位。
- **修复临界概率格式化错觉 (`0.6487 < 0.65` 不再显示为 `0.65 < 0.65`)**：新增 `_format_prob_for_threshold()`（前后端同步），常规保留 `2` 位小数，仅在 `2` 位小数四舍五入后与阈值视觉相等时展开至最多 `4` 位小数。
- **评估日志底部新增分页器**：在 **「⚙️ 设置 → 📋 评估日志」** 底部新增分页条，支持切换 `10 / 20 / 50 条/页` 及 `首页 / 上一页 / 下一页 / 末页`（筛选或切换页大小自动回到第 1 页并平滑定位列表顶部）。

---

## [v2.7.6] - 2026-11-27
### 🧠 判断模型互斥勿扰分类与对话快照深度净化
- **消除 `topic_category` 与 `skip_reason` 双题自相矛盾**：移除独立的 `skip_reason` 题，将勿扰原因直接整合为 `topic_category` 互斥单选项（`dnd_resting` 休息/睡觉/洗澡、`dnd_busy` 上课/实验/专注、`dnd_just_chatted` 刚聊过/道别、`dnd_no_topic` 暂无自然话题），所有 `dnd_*` 均走安全一票否决并直接展示中文原因；同时在解析与文案构造中彻底屏蔽 `ok_to_reach_out` 误拼入拦截理由。
- **三类对话快照噪音清洗与时间线提炼 (`_load_recent_dialogue`)**：
  - 保留底层历史交替以兼容 Gemini / Claude 角色规范，在生成判断模型上下文快照时过滤 `（系统定时关注：...）` 伪 `user` 占位消息（并往前补足真实轮次），同时将紧跟其后的助手消息标为 `assistant(上次主动发过)`；
  - 剥离 `<system_reminder>...</system_reminder>` 冗余注入文本，并从中提取精简时间前缀（如 `[21:19]`）辅助判断时间跨度；
  - 统一清洗 `&&reply&&` 与 `<think>...</think>` 控制标记及多余换行。
- **防连环主动发消息状态提示**：当过滤后的最近一条对话为 `assistant(上次主动发过)`（用户尚未回复）时，在状态卡中显式追加「上次互动状态：上一条消息由助手主动发出，对方尚未回复」提醒。

---

## [v2.7.5] - 2026-11-27
### ✏️ 单次日程编辑、完整生命周期与一键全量备份恢复
- **单次日程恢复完整生命周期（闹钟不再提前标成已完成）**：提前闹钟触发后仅通过防重锁记录已提醒，不再立即将日程标为 `done=True`；未开始/进行中期间保持在活跃时间轴并严格触发 `pause_jev_during_busy` 忙碌保护，过了结束时间自然转入「✅ 今日已完成清单」。
- **新增「✏️ 编辑单次日程」弹窗**：在「📌 单次日程与停课」任意日程旁可直接修改日期、起止时间、标题、地点、备注与提醒参数，并同步清理当天冲突覆盖。
- **忙碌暂停逻辑更精准**：`get_ongoing_busy_item()` 仅把「固定课程」与「单次日程」计为进行中忙碌时段，定时周期打卡不再误暂停判断模型。
- **一键全量数据备份与恢复**：在「⚙️ 设置 → 🔒 推送与调试」新增 **「💾 全量数据备份与恢复」**，可一键导出全部课表档案、课程、日程、周期任务、备忘、回收站与设置（自动剔除 `jev_api_key` 防密钥泄露），并支持跨设备一键无损还原。

---

## [v2.7.4] - 2026-11-27
### 💡 可展开透明评估日志 + 三类模板与「今日」覆盖彻底同步 (`today_only`)
- **评估日志白话解释 + 点击展开看完整正文与上下文**：
  - 为原生 `/v1/systemone` 新增第 4 个 `skip_reason` 细分判断维度（休息睡觉 / 忙碌专注 / 刚聊过道别 / 紧接着有本地闹钟 / 暂无合适话题），即使高概率遇上 `do_not_disturb` 也会在日志里直白写明具体原因（`verdict_explain`）。
  - 在 **「⚙️ 设置 → 📋 评估日志」** 点击任意日志卡片或 **「▸ 详情」**，可直接展开查看 **💡 完整判定/拦截原因**、**📨 未截断完整发送正文 (`sent_full`)**，以及当时喂给判断模型的完整上下文快照 / 闹钟触发依据。
- **彻底解决“日程/课表/周期任务里关了，今日里还在”的双端不同步**：
  - 当在「📌 日程 / 📅 课表 / 🔁 周期任务」或通过 AI 修改某项模板提醒开关、提前时间或时间点时，自动同步清理当天 `daily_course_overrides` 中的冲突覆盖层（不再被旧覆盖顶着亮起或继续触发）。
  - 为 `manage_courses_and_schedules` 新增 **`today_only` 参数**：对话说“**今天**这节课/日程/任务先关掉”时 AI 只走 `scope="day"` 仅改当天；若说“以后都关掉”则修改模板并同步清掉今天的旧覆盖，三类全面统一。

---

## [v2.7.3] - 2026-11-27
### 🛡️ 周期任务代码级时间窗隔离（彻底杜绝大模型白天提前催晚间定时任务）
- **「当下待督促」与「未到点（未来）」物理拆分 (`classify_pending_daily_tasks`)**：
  - 无固定钟点的全天弹性任务全天可提醒；**定时必达任务**在设定时间前彻底交给轨道 A 本地硬闹钟，不暴露进判断模型待办清单（仅当已过点仍未打卡时才允许补催）；**定时弹性任务**仅在临近（提前 `<= 60 分钟`）或已过点时出现。
- **状态卡脱敏 + `daily_task_nudge` 硬拦截**：[proactive_engine.py](proactive_engine.py) 状态卡中未到点定时任务不再列出任务标题，仅备注数量；若判断模型仍误选 `daily_task_nudge` 且当下无待催任务，代码层 `_apply_decision_guards()` 直接拦截放行。
- **实时无感看板语义修正**：`[实时状态看板]` 将未到点定时任务明确标为 `(未到点:23:20收尾...)`，不再误导主聊天模型提前念叨。

---

## [v2.7.2] - 2026-11-27
### 🐛 修复「☀️ 今日」日期选择器与前/后一天切换无效的问题
- **修复 `/day` 与 `/export` 后端请求参数读取兼容性**：`api_day_overview()` 此前仅检查 `request.query`，而在 AstrBot (Quart/Flask) Web 运行时下查询参数位于 `request.args`（导致后端始终回落到 `"today"`）。现新增 `_get_query_param()` 同时兼容 `request.args`、`request.query_params`、`request.query` 与 `request.query_string`，并将 `/day` 路由同时开放为 `GET` / `POST`。
- **前端改为稳妥的 JSON POST 调用 (`POST /day`)**：避免 `Bridge SDK` 对 `GET` 路径中的 `?date=` 查询串做裁剪，切完日期同步刷新时间轴与当天命中周期任务。

---

## [v2.7.1] - 2026-11-27
### 📋 评估日志不设上限 + 可调自动清理 & README 首页挂接更新日志
- **评估日志取消 8 条硬上限，改为按天自动清理**：不再强制只保留最近 8 条，改用毫秒/时间戳生命周期管理；在 **「⚙️ 设置 → 📋 评估日志」** 新增 **自动清理周期**（`3 / 7 / 14 / 30 天` 或 `关闭（长期保留）`，默认 `7` 天），后台巡检与刷新日志时自动过期清理。
- **日志筛选与快速清理工具**：新增 `全部 / 仅已推送 / 暂不打扰 / 🧪 手动测试` 过滤胶囊、单条删除 `×`、一键 **「🧪 清测试」** 以及二次确认 **「🧹 清空日志」**。
- **GitHub 主页直接展示更新日志**：在 `README.md` 正文新增 **「📑 更新日志」** 摘要与 `./CHANGELOG.md` 直链。

---

## [v2.7.0] - 2026-11-27
### ✨ 三类今日隔离、多周期详细任务、今日已完成清单与日程回收站
- **「☀️ 今日」三类统一隔离 (`仅今日 ×`)**：不止固定课程，**单次日程**与**周期任务**在「☀️ 今日」修改提醒开关、提前分钟或今日执行时间也严格写入 `daily_course_overrides`（仅当天生效，不改动长期模板），支持穿透已关闭的模块总开关，点击 `仅今日 ×` 一键撤回。
- **「🔁 周期任务与详细要求」全面升级**：
  - 支持三种重复周期：**每天 (`daily`)**、**自定义隔几天 (`interval`，可设每隔 N 天并锚定开始日)**、**指定星期 (`weekdays`，周一~周日多选)** 与可选起止日期，仅命中当天的任务展示在「☀️ 今日」并按周期计算连续打卡。
  - 新增 **「✏️ 编辑」** 弹窗配置多行 **详细任务要求 (`description`)**（AI 闹钟提醒与判断模型会读取并按要求督促）与可选 **子步骤清单 (`checklist`)**（勾选完成全部子项自动完成当日打卡）。
- **「☀️ 今日」活跃时间轴与「✅ 今日已完成清单」自动分流**：已结束固定课程、已完成单次日程、今日已打卡周期任务与今日已完成备忘自动收进底部可折叠清单（支持撤销恢复或移入回收站），保持主时间轴聚焦待办。
- **「📌 日程 → 🗑️ 回收站」软删除与自动清除**：删除单次日程、周期任务、备忘或点击「🧹 清理已完成」会先暂存至 `trash.json`（历史停课仅清理昨天及更早，绝不误伤今日停课），支持一键恢复、彻底删除与清空；默认自动保留 **7 天**（支持 `3 / 7 / 14 / 30` 天切换），到期自动彻底清除。

---

## [v2.6.6] - 2026-11-27
### 🧹 精简回归稳定零延迟直发（保留完整正文日志与标签净化）
- **移除实验性事件队列管线唤醒与管线切换项**：由于不同环境下 `event_queue` 异步管线存在超时等待，现回归稳定极速直发，避免任何等待阻塞；改后推送响应零超时、稳定性更高。
- **保留全部实用增强**：继续在 AstrBot 控制台日志与侧边栏「⚙️ 设置 → 📋 评估日志」完整显示每次推送的正文内容（`📨` 预览），并保留对 `&&reply&&`、`&&emoji&&` 与 `<think>` 等残余控制标签的三重自动净化。

---

## [v2.6.5] - 2026-11-27
### 🔧 修复 AstrBot v4.29 完整管线私聊枚举识别 & 放宽响应等待超时
- **改用官方 `astrbot.api.platform` 导入 `MessageType` / `AstrBotMessage` / `PlatformMetadata`**：修复此前因部分平台枚举类在子模块未命中、退回纯字符串导致 `WakingCheckStage` 未识别私聊（`MessageType.FRIEND_MESSAGE`）而拦截合成唤醒事件的问题。
- **管线等待超时由 35 秒放宽至 60 秒 + 增加状态诊断日志**：为记忆插件反思与表情包/分句插件留足处理窗口，并在等待超时日志中补充打印 `is_wake`、`msg_type` 与 `stopped` 状态以便快速排查。

---

## [v2.6.4] - 2026-11-27
### 🎛️ 主动消息推送管线三档手动切换
- **新增「主动消息推送管线」设置（`wakeup_delivery_mode`）**：在「⚙️ 设置 → 🔒 推送与调试」新增即选即生效的通道切换，支持三档模式：
  - **`auto`（自动，默认）**：优先走 AstrBot 完整事件管线（兼容表情包、分段气泡、记忆与工具），环境不可用或超时自动无缝回退轻量直发。
  - **`pipeline`（强制完整管线）**：严格仅走主消息管线、不降级，方便直接验证表情包/分段等插件联动效果。
  - **`direct`（轻量纯文本直发）**：跳过其他插件，快速直发已净化纯文本（自动清洗 `&&reply&&` 等残留符号），更省 token。
- 评估日志与「一键测试唤醒」结果卡片同步清晰展示本次实际走过的推送通道（`完整管线` / `轻量直发` / `直发兜底`）。

---

## [v2.6.3] - 2026-11-27
### 🚀 真·完整插件管线主动唤醒 & 全链路推送正文日志
- **优先走 AstrBot 原生完整消息管线唤醒（`_wake_via_full_pipeline`）**：触发主动提醒或软陪伴时，优先构造合成 `AstrMessageEvent` 投入 `context.get_event_queue()`，完整触发已安装的记忆插件、工具调用、**表情包插件**、**气泡分段/控制标记装饰插件**（`on_decorating_result` 等）；若当前环境无队列或超时，则自动无缝回退到安全直发模式。
- **推送正文全链路可见（控制台 + 侧边栏评估日志）**：AstrBot 控制台日志与侧边栏「⚙️ 设置 → 📋 评估日志」同步打印/展示实际发出的推送正文预览、是否包含图片/表情包以及通道标识（`完整管线` / `直发兜底`），不再只看到“已成功推送”。
- **合成唤醒防自循环污染**：追踪私聊活跃状态会自动跳过插件自身发出的合成唤醒事件，避免重置用户的 `last_chat_ts` 沉默计时。

---

## [v2.6.2] - 2026-11-27
### 🧹 主动推送纯文本净化（拦截 `&&reply&&` 等其他插件控制标记外泄）
- **历史上下文、提示词与出口消息三重过滤**：新增 `_sanitize_proactive_reply()`，自动清洗传给大模型的最近对话中的 `&&reply&&` / `&&emoji&&` / `<think>` 等插件控制标记或推理标签，在主动唤醒指令中明确禁止输出插件控制标记，并在发送消息及写回对话历史前再次兜底剥离，彻底杜绝主动消息末尾附带 `&&reply&&` 等字符的问题。

---

## [v2.6.1] - 2026-11-27
### ✨ 今日精细化穿透控制、状态实时同步与彻底防干扰清理
- **「☀️ 今日」`仅今日 ×` 支持单独穿透关闭的模块总开关**：当设置页「固定课程准点闹钟」或「单次日程准点闹钟」总开关关闭时，「☀️ 今日」对应项目同步显示为关态（`模块已关`）；在「☀️ 今日」单独拨开某节课或日程后自动合并为 **`仅今日 ×`**（隐藏 `模块已关`），到点必达提醒，次日自动恢复且不改动总开关或课表本体；点击 **`仅今日 ×`** 可随时撤回今日临时修改。
- **全局一键收归同步清理今日提前时间 + 设置页实时角标**：点击课程 **`↺ 全部跟随`** 会同时清理总课表自定义时间以及今日及之后临时改过的提前分钟，同时**保留**「☀️ 今日」手动切过的课程开关；「⚙️ 设置」旁实时显示 `✓ 全部已跟随` / `有 N 项未跟随` 状态角标。
- **彻底清除 `state.json` 遗留配置 + 工具新增 `update_settings`**：自动移除旧版遗留在 `state.json` 中的 `settings_overrides`，确保磁盘全局只留 `settings.json` 一份配置；并在唯一聚合工具 `manage_courses_and_schedules` 新增 `update_settings` 动作，支持在对话中直接查看与修改 `quiet_hours`、`pause_jev_during_busy`、分模块总开关等偏好（实时热生效，阻止误改敏感密钥）。

---

## [v2.6.0] - 2026-11-27
### 🔗 提醒提前时间「三层继承机制」（今日临时 > 单项自定义 > 全局默认）
- **全局默认修改即时联动全站**：给 `Course` 与 `ScheduleEvent` 引入 `custom_advance` 标记（默认 `false`，已有导入课表与历史数据平滑兼容）。未单独定制的课程与日程自动继承「⚙️ 设置」里的全局默认提前分钟，保存 `5` 分钟后，总课表、周课表、日程列表、今日时间轴与后台闹钟**同步立刻变成 `5` 分钟**。
- **单项特例稳妥保留 & 随时还原**：在「📅 全部课程」或「📌 日程」单独修改某一项的提前时间会自动标记为 `custom_advance=true`（显示 **`自定义`** 徽章，后续改动全局默认不会冲掉它），旁置 **`↺`** 按钮可随时一键恢复跟随全局默认。
- **修复「今日」仅切开关冻结时间的问题**：重构 `toggle_day_course_remind`，在「☀️ 今日」仅开关课程闹钟时不再把旧提前分钟冻结进 `daily_course_overrides`，当天课程仍继续跟随设置页全局默认自动更新。
- **全局一键收归**：在「⚙️ 设置 → 提醒与偏好」与「批量管理全部课程提醒」弹窗中新增 **`↺ 全部跟随`**，一键把所有单独定制过的课程或日程全部重置回跟随全局默认。

---

## [v2.5.0] - 2026-11-27
### 🎯 单一配置真源（消灭两端打架）& 全新四分区「⚙️ 设置中心」
- **全部配置收口至侧边栏唯一真源 (`settings.json`)**：
  - 精简 `_conf_schema.json`，移除原本与侧边栏重复打架的 20 项配置表单，改为清晰提示引导前往侧边栏「💓 心跳日程伴侣 → ⚙️ 设置」统一管理，彻底消除“在插件设置页改完、侧边栏不变”的冲突。
  - 首次升级自动执行无损迁移：保留你在旧版 AstrBot 插件配置页与旧侧边栏改过的非默认值（如提前时间、免打扰时段、已存密钥等）并写入 `settings.json`，此后全局唯一读写 `settings.json`，侧边栏改动实时热生效且无需重载插件。
- **全新四分区现代设置中心 (`#tab-proactive`)**：
  - 拆分为 **「🔔 提醒与偏好」「🧠 判断模型」「🔒 推送与调试」「📋 评估日志」** 四个子分区，顶部常驻 **`💾 保存全部设置`** 按钮与 **`● 有未保存修改`** 状态角标。
  - 「提醒与偏好」全面升级为列表式设置行与 `.switch-pill` 拨动开关（含分模块总闸 + 默认提前分钟行、免打扰快捷预设），视觉更清晰紧凑。
  - 「推送与调试」新增可选测试场景备注输入，方便随时测试人设唤醒效果。

---

## [v2.4.0] - 2026-11-27
### 🔔 三层提醒控制体系 + 今日开关与课表彻底分离 + 自定义提前分钟
- **今日课程临时覆盖与课表本体解耦**：在「☀️ 今日」时间轴关闭或修改某节课提醒时，改为写入 `daily_course_overrides`（仅当天生效并显示 `仅今日` 徽章），彻底修复此前关闭今日课程把整门课表都关掉的问题，次日及下周课表自动恢复长期默认设置。
- **三模块独立提醒开关（支持只开课表或只开日程）**：新增 `enable_course_reminders`（固定课程闹钟）、`enable_schedule_reminders`（单次日程闹钟）与 `enable_daily_task_reminders`（每日任务必达闹钟）三个独立开关，同时放在「📅 课表」「📌 日程」顶条与「⚙️ 设置」中，开关间完全独立且不影响 AI 对话知晓安排。
- **今日一键静音 / 恢复 (`POST /day/mute`)**：在「☀️ 今日」时间轴右上角增加 **「🔕 今日全部静音 / 🔔 恢复今日提醒」** 按钮，一键停掉当日全部闹钟而不影响明天与课表。
- **自定义提前提醒分钟（0~180 分钟）+ 批量统一**：所有课程、日程、每日任务的提前时间控件升级为自由数值输入（自带常用快捷下拉 `0 / 5 / 10 / 15 / 20 / 30 / 45 / 60 / 90 / 120` 分，`0` 代表准点提醒）；支持在「⚙️ 设置」自定义新增课程/日程默认提前分钟，并在「📅 课表 → 课表工具」新增 **「⏱️ 批量管理全部课程提醒」** 弹窗（一键全开 / 一键全关 / 一键统一提前分钟）。

---

## [v2.3.0] - 2026-11-27
### 🎨 单侧边栏四界面清爽重构 & 判断模型全路径深度识别与直配
- **重构极简一行顶栏与四大独立界面**：
  - 将原双行课表工具栏、统计栏与巨大内联表单从首页移除，精简为一行顶部导航（**`☀️ 今日` / `📌 日程` / `📅 课表` / `⚙️ 设置`** + 右侧「陪伴开关」与「判断模型状态徽章」）。
  - **`☀️ 今日`**：首屏直出今日时间轴、每日打卡与备忘，记日程改为弹窗、`👁️ AI视角` 改为按需抽屉，大幅提升可读性。
  - **`📌 日程`**：拆分为「📌 单次日程与停课」「🔁 每日任务与习惯」「📝 随手备忘录」三大子界面，新增表单支持折叠。
  - **`📅 课表`**：把课表档案切换、教学周选择、周课表网格、全部课程及收纳菜单（导入 / 导出 / 学期作息 / 多课表管理 / 清空）全部收口为独立课表工作台，不再干扰日常界面。
  - **`⚙️ 设置`**：集中管理判断模型连接、私聊会话锁定、免打扰策略与评估记录。
- **彻底解决插件配置只能选大语言模型的问题**：
  - 升级判断模型扫描引擎为**全路径深度扫描**：兼容 AstrBot `cmd_config.json`（含 Rerank / 非聊天源 / `provider_sources`）与 `data/config`、`data/plugin_data` 嵌套插件配置文件（最多递归 4 层）。
  - 在侧边栏「⚙️ 设置」中新增 `<optgroup>` 分组选择器（优先显示专用判断模型）、**⚡ TypeSafe Jev / 硅基流动 Kev-4B 一键预设**、**🔍 重新全盘扫描** 与侧边栏安全直配表单（`jev_api_base` / `jev_api_key` / `jev_model`，前端仅返回脱敏状态，严禁回传明文 Key）。

---

## [v2.2.0] - 2026-11-26
### 💓 插件品牌独立为「心跳日程伴侣」+ 原生 System One 判断模型 + 双模式每日任务
- **独立品牌更名与无损数据迁移**：插件标识更新为 `astrbot_plugin_mindful_mate`（展示名：**💓 心跳日程伴侣**），可与旧版 `astrbot_plugin_schedule` 并存而不互相覆盖；首次启动若检测到原 `plugin_data/astrbot_plugin_schedule/` 目录中有数据，自动无损复制迁移课表、日程、停课记录与多课表档案。
- **原生 `/v1/systemone` 概率决策协议**：完整支持 TypeSafe Jev 与硅基流动 `kev-4b` 的 `/v1/systemone` 接口（`noul` 触发概率 + `choice` 话题选择 + `score` 时机打分），并保留 `openai_chat` 兼容模式及可调阈值 `jev_threshold`（默认 `0.65`）。
- **自动读取已配置判断模型**：无需重复填写 Key，自动按优先级识别：① 插件手动覆盖配置；② `_special: select_provider` 下拉选中的 AstrBot 提供商；③ AstrBot 已配置的含 `jev` / `kev` / `system-one` / `typesafe` 提供商；④ 同目录其他插件（如 Heartflow）已保存的 Jev 配置；⑤ `TYPESAFE_API_KEY` 环境变量；⑥ 可选复用主聊天模型。
- **双模式每日任务 (`daily_tasks.json`)**：
  - **准点必达模式**（设具体时间且开启 `🔔`）：走轨道 A 本地 30 秒定时闹钟，**绝不经判断模型拦截**，当日未打卡到点必提醒，已打卡自动跳过。
  - **弹性关心模式**（无时间或关闭 `🔔`）：交由 Jev / Kev-4B 结合对话与作息择机温柔督促。
- **侧边栏新增与调试能力**：今日总览与日程页支持每日任务一键打卡、连续天数统计与模式切换；策略页新增判断模型来源选择器、协议/阈值调节及 **🧪 立即测一次判别打分** 干跑调试按钮。
- **文档与版本规范完善**：全面重写正式版 [README.md](./README.md) 使用说明书，对齐 `main.py` 启动日志版本号为 `v2.2.0`，并规范输出带版本号的发布压缩包 `astrbot_plugin_mindful_mate_v2.2.0.zip`。

---

## [v2.1.0] - 2026-11-26
### 🖥️ 统一侧边栏 5-Tab 控制面板 & 主动陪伴升级
- **收口独立网页至原生侧边栏**：移除 `web_dashboard.py` 与独立端口密码配置，在 AstrBot 原生侧边栏集成 **☀️ 今日总览**、**📌 日程与备忘**、**🗓️ 周课表网格**、**📚 全部课程** 与 **🤖 主动陪伴与策略** 五大面板。
- **当日全日程时间轴与逐项独立控制**：今日总览按时间顺序列出当天全部课程与日程，每项均可独立开关闹钟与提前分钟数（15/30/60 分钟），关闭闹钟后 AI 依然知晓该安排；独立日程列表支持按今日/未来待办/已完成/停课筛选。
- **主动陪伴与时间阶段感知**：状态卡片精准标注每门课/每条日程的实时阶段（如“刚结束 18 分钟”“距开始 40 分钟”），支持上课/日程期间自动暂停判断模型闲聊（`pause_jev_during_busy`）、留空独立接口时可选复用主聊天模型、侧边栏热启停及透明评估日志。
- **5 项稳定性与安全修复**：
  1. 修复编辑课程/日程保存时重置 `remind` / `advance_min` / `done` 字段的问题。
  2. 新增私聊会话锁定（`/课表 绑定` 或侧边栏一键锁定），防止多好友私聊劫持推送目标。
  3. 状态看板改用 `extra_user_content_parts` + `TextPart.mark_as_temp()`，全模型 100% 前缀缓存安全且避免 Claude / Gemini 报 `400`。
  4. 闹钟改为消息实际推送成功后才写入防重锁与 `done=True`，并补充 `22:00` 后次日凌晨跨零点日程检查。
  5. 优化聚合 `@llm_tool("manage_courses_and_schedules")` 描述，支持 AI 在聊天中自然记录用户随口提及的课程、单次日程与备忘。

---

## [v2.0.0] - 2026-11-26
### 🏗️ 模块化解耦架构重构与主动陪伴系统上线
- **架构完全解耦**：重构为 `storage.py`（数据中枢）、`schedule_manager.py`（核心业务层）、`proactive_engine.py`（主动提醒与思考引擎）与 `main.py`（薄胶水入口），支持按配置热插拔启停。
- **旧版数据无损迁移与多库分离**：自动补全旧版课程 `id`、`remind`、`advance_min` 与日程 `done` 字段，新增随手备忘录 `memos.json` 与防重/会话状态 `state.json`。
- **零工具冗余与前缀缓存安全**：合并旧工具为唯一聚合 `@llm_tool("manage_courses_and_schedules")`，状态看板仅作为临时片段附着在当前用户消息，绝不改写 `system` 与 `tools` 前缀。
- **双轨主动唤醒机制**：支持 30 秒准点课程/日程闹钟、自定义多时段免打扰、沉默冷却、潜意识哨兵与完整人设跨平台唤醒。
- **封面配置**：新增 `logo.png` 插件封面（512×512）与 `metadata.yaml` 展示信息。

---

## 🕰️ 前身版本历史（`astrbot_plugin_schedule`）

以下为插件更名前作为「智能课表与日程管家 (`astrbot_plugin_schedule`)」阶段的完整演进记录：

## [v1.9.2] - 2026-11-23
### 🧹 界面精简
- **彻底隐藏周课表网格中的非本周课程**：移除「显示非本周课程（半透明预览）」开关，在「🗓️ 周课表网格」中始终仅展示当前所选教学周有课的课程，界面更加清爽直观。

---

## [v1.9.1] - 2026-11-22
### ⚡ 性能优化与合规升级（通过官方插件上架审查）
- **保护大模型 Prompt 缓存命中率**：在 `@filter.on_llm_request()` 中移除对 `req.system_prompt` 的动态改写，改用 `req.extra_user_content_parts.append(TextPart(...).mark_as_temp())` 注入本轮临时课表上下文，既不破坏大模型服务端前缀缓存，也不污染长期对话历史。
- **默认按需调用工具**：将 `_conf_schema.json` 中的 `auto_inject_today_context` 默认值调整为 `false`（推荐使用 `@llm_tool("query_schedule")` 按需查询，大幅节省日常闲聊 Token 消耗；需要常驻感知时可随时在配置页开启）。

---

## [v1.9.0] - 2026-11-21
### 🧹 精简与重构
- **移除教务处登录抓取模块，专注于标准文件导入**：
  - 删除 `core/edu_scraper.py`、后端 `/edu/*` 相关接口及前端「🎓 教务处登录导入」弹窗，仅保留稳定纯粹的 **「📥 导入课表 (.ics/.json)」** 与 **「📤 导出课表 (.ics/.json)」** 功能。
  - 精简 `requirements.txt` 依赖，移除 `httpx`、`beautifulsoup4` 与 `pycryptodome`，仅保留轻量核心依赖 `icalendar>=5.0.0` 与 `python-dateutil>=2.8.2`。

---

## [v1.8.2] - 2026-11-21
### ✨ 优化与新增
- **默认隐藏非本周课程**：WebUI「🗓️ 周课表网格」默认关闭非本周课程显示（`showInactiveCourses: false`），网格仅干净展示当前选中教学周真正要上的课（可通过右上角复选框按需开启半透明预览）。
- **新增「本周 / 下周有效课表」AI 查询模式**：`@llm_tool("query_schedule")` 新增 `this_week`（本周有效课表）与 `next_week`（下周有效课表）查询支持，后端直接过滤掉非当周课程返回给大模型。
### 🐛 修复
- **修复 AI 误读单双周与分段周次的问题**：后端 `format_all_courses_summary` 改用精准周次描述器（输出 `1-15单周`、`2-16双周`、`1-8,10-16周` 等），并在每门课后显式标注 `（本周有课）` 或 `（本周无课）`，彻底避免机器人算错周次。

---

## [v1.8.1] - 2026-11-21
### 🐛 修复
- **统一顶部课程门数统计口径**：将顶部课表档案切换下拉框、教学周右侧的课程数量小徽章以及后端 `list_profiles` 接口统一按**同名去重后的实际课程门数**统计（如 `16 门课程 (27 时段)`），与「📚 全部课程管理」Tab 保持完全一致。

---

## [v1.8.0] - 2026-11-21
### 🐛 修复
- **修复教师与上课教室错位/重复问题**：
  - 针对 WakeUp 课程表导出的 `.ics` 中 `LOCATION="天工南212 王新蕾"` 与 `DESCRIPTION` 多行格式，修复了解析器把教室名误填入任课教师字段的问题。
  - 在 `Course.from_dict()` 与 `ScheduleStorage.load_courses()` 中加入自动纠偏与落盘保存机制，无需重新导入课表即可自动修复已有 `courses.json` 中的教师与教室数据。
- **元数据完善**：更新 `metadata.yaml` 与 `main.py` 作者信息与 GitHub 仓库地址。

---

## [v1.7.0] - 2026-11-21
### ✨ 新增
- **同名课程多时段聚合卡片（方案 A）**：
  - 在「📚 全部课程管理」Tab 中，同一门课在不同星期、不同节次或不同周次的多个上课时段自动聚合到同一张课程卡片下。
  - 卡片顶部显示汇总信息（总时段数、总周次范围、任课教师），并提供 **「＋ 增加时段/周次」**（自动预填课名/教师/教室/颜色）和 **「🗑️ 整门删除」** 按钮。
  - 卡片内部内嵌展示每个具体时段的星期、节次、起止时间、周次胶囊（高亮本周是否上课）及教室，支持单时段独立编辑或移除。

---

## [v1.6.0] - 2026-11-21
### ✨ 新增
- **同时间段多门课「主卡 + 底部折叠抽屉条」视图（方案 C）**：
  - 解决同一大节（如第 7-8 节）存在多门不同周次课程时上下平分导致视觉错位的问题。
  - 当前周生效课程作为主卡完整占满对应节次跨度，其他周次课程在格子底部折叠为 `24px` 紧凑抽屉窄条；点击底部抽屉条或主卡右上角 `⇄ 1/2` 胶囊即可原地切换展开。

---

## [v1.5.0] - 2026-11-21
### ✨ 新增
- **课表导出功能 (`📤 导出课表`)**：
  - 支持将当前课表导出为标准 **iCalendar (`.ics`)** 日历文件（可直接导入 iOS/Android 系统日历、Outlook、Google Calendar），自动按学期作息展开每次课，并支持自动剔除已标记停课的日期、合并临时日程。
  - 支持导出为 **完整备份包 (`.json`)** 或 **仅固定课程数组 (`courses.json`)**，提供在线预览、一键下载文件与一键复制到剪贴板。

---

## [v1.4.0] - 2026-11-21
### ✨ 新增
- **多份课表档案管理与切换 (`🗂️ 多课表管理`)**：
  - 支持创建、保存、重命名、复制和删除多份独立课表（如多学期课表、室友课表、考研时间表），每份课表拥有独立的作息配置、固定课程和临时日程。
  - WebUI 顶部标题旁提供下拉框一键秒切，AI 工具 `query_schedule` 与 `manage_schedule_event` 同步支持跨课表查询、切换 (`switch_profile`) 与新建 (`create_profile`)。

---

## [v1.3.0] - 2026-11-21
### ✨ 新增
- **「📚 全部课程管理」Tab 页**：支持查看本学期全部固定课程总表、关键词实时搜索、按星期筛选、顶部表单快速添加课程。
- **一键清空所有课程 (`🗑️ 清空课表`)**：WebUI 顶部与列表页新增带二次确认的一键清空按钮，AI 工具新增 `clear_all_courses` 与 `delete_course` 操作。

---

## [v1.2.0] - 2026-11-21
### ✨ 新增
- **🎓 教务处自动登录与课表一键导入 (`core/edu_scraper.py`)**：
  - 支持新版正方教务 (`/jwglxt`，内置 RSA 加密)、强智科技教务 (`/jsxsd`)、旧版正方 (`default2.aspx`) 及通用教务系统的账号密码 + 图形验证码直连抓取。
  - 支持内置网页打开、Cookie 免密抓取、直接粘贴教务处课表网页 HTML 源码或 WakeUp 导出文本一键解析导入。

---

## [v1.1.0] - 2026-11-21
### ✨ 新增与修复
- **新增「是否开启课前主动提醒」开关**：在 `_conf_schema.json` 与 WebUI 顶部栏新增提醒开关（默认关闭，仅在用户询问机器人时回答课表，平时不主动打扰）。
- **修复 WebUI Bridge SDK 通信**：显式引入 `/api/plugin/page/bridge-sdk.js` 并增加同源 API 自动回退机制。

---

## [v1.0.0] - 2026-11-21
### 🎉 初始版本
- 完成插件基础架构开发：`SemesterConfig` / `Course` / `ScheduleEvent` 模型、JSON 线程安全持久化存储、`.ics` (`RRULE` 展开) 与 `.json` 解析器、教学周与单双周推算引擎。
- 注册 `@llm_tool` 大模型工具：`query_schedule` 与 `manage_schedule_event`。
- 实现 WebUI 侧边栏可视化视图 (`views/schedule-manager/`)：7 列周课表网格、周次复选胶囊弹窗、学期作息设置及临时日程与调课管理。
