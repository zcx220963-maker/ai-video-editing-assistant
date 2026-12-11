# Memory v2 Design

> 状态：Draft v0.1
> 日期：2026-12-01
> 范围：`backend/agent_framework` 及各 Agent 的记忆设计与 Graphiti 接入方案
> 目标：在保持现有会话、计划卡、剪辑、渲染和 WebSocket 行为不变的前提下，引入项目级、时序化、可追溯的长期记忆。

## 1. 背景与结论

现有记忆系统主要面向个人助手场景：

- 按 `(user_id, category)` 保存整块文本。
- 分类只有 `user` 和 `tool`。
- 通过关键词命中召回。
- 注入预算约 1.4 KB。
- 缺少项目、版本、实体、关系、有效时间和证据。
- 新目录 `memory_layer/` 提供了结构化记忆雏形，但明确未接入主流程。

现有记忆可以回答“用户喜欢竖屏”，但不能可靠回答：

- 第 3 镜为什么从蓝色改成橙色。
- 某个改动属于哪一版影片。
- 上一次渲染是否只是 RenderAttempt，还是产生了新 FilmVersion。
- 某个角色或素材在哪些镜头中出现。
- 用户是否明确否决过某类方案。
- 某条决定由哪一次 run、哪一个 Agent、哪一份数据产生。

因此 Memory v2 不继续扩展原来的文本记忆，而是使用：

- PostgreSQL 保存硬事实、事件账本、参数、证据和审计。
- Graphiti 保存实体、关系、事实有效期和跨版本变化。
- MinIO 与 Artifact 保存分镜、代码、音频、时间线和成片。
- ContextBuilder 为不同 Agent 生成经过权限过滤和预算控制的内存上下文。

Memory v2 的核心定义：

> 一个对话是一部影片，一次结构变化产生一个可追溯版本，每个决定带证据和有效期，每个 Agent 只看到自己需要的记忆视图。

## 2. 已确定的产品约束

| 项目 | 决策 |
|---|---|
| 使用范围 | 个人创作 |
| 对话与影片 | 一个对话始终只有一部主片和多个版本 |
| 项目标识 | `conversation_id` 等于逻辑上的 `film_id` |
| 新 FilmVersion | 分镜、镜头代码或时间线发生变化 |
| RenderAttempt | 同一 FilmVersion 的重新渲染 |
| 版本标识 | `artifact_id` 加稳定 `revision_hash` |
| 渲染标识 | `render_job_id` |
| 记忆框架 | Graphiti |
| 图数据库 | 本地 FalkorDB |
| 抽取模型 | 云端 LLM |
| Embedding | 云端多语言 Embedding |
| 原始媒体 | 不发送到云端记忆系统 |

## 3. 目标与非目标

### 3.1 目标

- 支持当前影片内部的实体、关系、决策和历史版本。
- 支持用户级长期偏好，并避免一次临时修改变成永久偏好。
- 支持“上一次那个蓝色片子”这类跨对话摘要召回。
- 支持计划修改、镜头重写、时间线变化和渲染结果的结构化记录。
- 支持主 Agent、导演、写手、质检和 Team 子 Agent 的不同记忆视图。
- 保持原有记忆系统作为可回退路径。
- Graphiti 关闭或不可用时，不阻断 Agent、剪辑和渲染。

### 3.2 非目标

- 不把完整聊天记录写进图谱。
- 不把视频、音频、完整代码或时间线 JSON 发送给云端记忆模型。
- 不让模型自由决定所有长期事实。
- 不用 Graphiti 替代 Checkpoint、Artifact、MQ 或 Session。
- 不在第一阶段重写 Agent 主循环。
- 不修改现有 WebSocket、计划卡和渲染接口协议。

## 4. 总体架构

```text
用户 / Web / 定时任务
        |
        v
主 Agent / 简洁视频链 / 剪辑 Agent
        |
        +---- 当前任务状态：Session + Checkpoint + Artifact
        |
        +---- MemoryGateway
                |
                +---- PostgreSQL
                |     memory_events
                |     hard constraints
                |     audit / evidence
                |
                +---- Graphiti
                |     entity / relationship / temporal facts
                |
                +---- GraphitiContextSource
                      context pack for each agent role
```

### 4.1 数据职责

| 组件 | 职责 |
|---|---|
| Conversation / Session | 对话边界与聊天历史 |
| Checkpoint | 当前 run 的执行状态与恢复点 |
| Artifact / MinIO | 分镜、代码、时间线、音频、成片 |
| PostgreSQL | 事实账本、硬约束、事件、审计、索引 |
| Graphiti | 实体、关系、时序事实、冲突与替代 |
| ContextBuilder | 组合记忆并控制注入预算 |
| AgentHook | 捕获生命周期和工具事件 |

### 4.2 Graphiti 运行形态

第一阶段在主应用进程内使用 `graphiti-core`，图数据库使用本地 FalkorDB。

```text
creation-app
  Agent + ContextBuilder + Graphiti client

memory-graph
  FalkorDB

Cloud API
  Graphiti extraction LLM
  Embedding model
```

如果后续 Storyline 或 Studio 需要直接查询图谱，再将 `graph_memory` 适配层抽为独立内部服务。

## 5. 记忆作用域

### 5.1 Graphiti 分组

Graphiti 0.32.1 的 `group_id` 只允许 ASCII 字母、数字、下划线和短横线，
因此内部作用域不能直接拼成 `u:{user}:c:{conversation}`。实现层使用稳定哈希：

```text
user_{sha256(user_id)[:24]}
    用户长期偏好和明确否定项

film_{sha256(user_id + conversation_id)[:24]}
    当前对话对应的唯一主片及其全部版本

agent_{sha256(user_id + agent_role)[:24]}
    某类 Agent 跨项目的程序经验
```

哈希只负责生成安全分组，原始 `user_id`、`conversation_id`、`film_id`
仍完整保存在 `memory_events` 与 Episode 正文中，可审计、可重建。

默认检索范围：

```text
user_{sha256(user_id)[:24]}
film_{sha256(user_id + conversation_id)[:24]}
```

跨对话检索只读取影片摘要和别名，不加载其他对话的完整图谱。

### 5.2 作用域说明

| 作用域 | 生命周期 | 内容 |
|---|---|---|
| `user` | 长期 | 用户偏好、明确反感项、常用配置 |
| `film` | 当前对话 | 当前影片、版本、镜头、角色、风格、决策 |
| `agent` | 长期 | 某类 Agent 的有效经验和工具教训 |
| `session/run` | 当前执行 | 临时指令、当前任务状态、未完成决定 |
| `artifact` | 产物生命周期 | 分镜、代码、时间线、音频、成片 |

## 6. 核心数据模型

### 6.1 图实体

```text
FilmProject
  film_id = conversation_id
  title
  status = draft | planned | rendering | completed | archived
  created_at
  completed_at

FilmVersion
  version_id
  artifact_id
  revision_hash
  status = draft | accepted | superseded | rejected
  created_at

RenderAttempt
  render_job_id
  version_id
  status = queued | running | done | failed
  created_at

Shot
  shot_id = film_id:s03
  index
  purpose

ShotRevision
  revision_id
  shot_id
  version_id
  artifact_ref
  status

Decision
  decision_id
  content
  scope
  valid_from
  valid_to
  confidence

AssetRef
  material_id
  artifact_id
  object_key
```

### 6.2 首选关系

```text
FilmProject HAS_VERSION FilmVersion
FilmVersion CONTAINS Shot
Shot HAS_REVISION ShotRevision
Decision CHANGED FilmProject
Decision CHANGED Shot
Decision SUPERSEDES Decision
ShotRevision DERIVED_FROM ShotRevision
FilmProject USES AssetRef
Shot DEPICTS Character
FilmProject HAS_STYLE Style
```

关系应尽量少而稳定。画幅、时长、字幕位置等小属性优先作为实体属性或 Decision 内容，不单独建节点。

## 7. 版本语义

### 7.1 FilmVersion

以下变化产生新的 `FilmVersion`：

- 分镜结构变化。
- 镜头代码内容变化。
- 时间线结构变化。
- 计划中镜头数量、顺序、时长或核心视觉方向变化。

### 7.2 RenderAttempt

以下变化只产生新的 `RenderAttempt`：

- 对同一版代码重新渲染。
- 同一时间线重新导出。
- 调整渲染质量、并发、缓存或输出路径。
- 渲染失败后原样重试或技术性重渲。

### 7.3 版本标识

```text
FilmVersion.version_id
    由图谱生成的稳定版本 ID

FilmVersion.artifact_id
    当前创作作用域，允许在分叉时变化

FilmVersion.revision_hash
    对分镜、镜头代码或时间线内容计算的稳定摘要

RenderAttempt.render_job_id
    现有渲染任务 ID
```

同一 `revision_hash` 重复渲染不得创建新 `FilmVersion`。

## 8. 事件账本

### 8.1 表结构

```sql
CREATE TABLE IF NOT EXISTS memory_events (
  id                  text PRIMARY KEY,
  user_id             text NOT NULL,
  conversation_id     text NOT NULL,
  film_id             text NOT NULL,
  artifact_id         text,
  version_id          text,
  render_job_id       text,
  run_id              text,
  agent_role          text,
  event_type          text NOT NULL,
  payload             jsonb NOT NULL DEFAULT '{}',
  evidence            jsonb NOT NULL DEFAULT '{}',
  dedupe_key          text NOT NULL UNIQUE,
  graph_group_id      text NOT NULL,
  graph_status        text NOT NULL DEFAULT 'pending'
                      CHECK (graph_status IN ('pending','processing','done','error')),
  graph_episode_uuid  text,
  error               text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS memory_events_film_idx
  ON memory_events(user_id, conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS memory_events_version_idx
  ON memory_events(conversation_id, version_id);
CREATE INDEX IF NOT EXISTS memory_events_run_idx
  ON memory_events(run_id);
CREATE INDEX IF NOT EXISTS memory_events_graph_idx
  ON memory_events(graph_status, updated_at);
```

### 8.2 事件类型

```text
film_created
requirement_confirmed
plan_submitted
plan_confirmed
plan_revised
shot_revision_created
shot_rewritten
timeline_revised
style_changed
asset_selected
render_attempt_started
render_attempt_succeeded
render_attempt_failed
film_rejected
film_accepted
film_completed
tool_lesson_recorded
```

### 8.3 事件示例

```json
{
  "event_type": "shot_revision_created",
  "user_id": "u_xxx",
  "conversation_id": "conv_xxx",
  "film_id": "conv_xxx",
  "artifact_id": "art_v2",
  "version_id": "ver_v2",
  "run_id": "run_xxx",
  "agent_role": "director",
  "reference_time": "2026-12-01T18:30:00+08:00",
  "facts": [
    "第3镜转场从 fade 改为 wipe",
    "第3镜继续使用橙色主色"
  ],
  "artifact_refs": [
    "shot:s03:v1",
    "shot:s03:v2"
  ],
  "evidence": {
    "source": "plan_confirmation",
    "user_message": "第三镜不要淡入，改成擦除"
  }
}
```

## 9. 写入设计

### 9.1 写入原则

- 由代码生成结构化 Event。
- 模型不能直接写长期项目事实。
- 项目事实和用户偏好在 PostgreSQL 先落账。
- Graphiti 只处理已确认的高信号事件。
- 所有写入必须幂等，依赖 `dedupe_key`。
- Graphiti 失败不能影响主流程。

### 9.2 写入流程

```text
业务动作
  -> MemoryEventBuilder
  -> memory_events(pending)
  -> Graphiti add_episode
  -> 云端实体和关系抽取
  -> 云端 Embedding
  -> 本地 FalkorDB
  -> memory_events(done)
```

### 9.3 不写入的内容

- 模型思考过程。
- 每个 LLM token。
- 完整聊天记录。
- 每个工具调用的完整日志。
- 大段镜头代码。
- 完整时间线 JSON。
- 原始视频和音频。
- 云端密钥和连接信息。

### 9.4 后台同步与失败恢复

MemoryEvent 只在业务事务中写入 PostgreSQL，不等待云端抽取。应用启动后由
`GraphMemoryService` 的单进程 worker 周期消费：

```text
pending
  -> processing
  -> done
  -> error -> 等待退避 -> processing

processing 超过租约
  -> pending -> processing
```

- 默认每 15 秒消费一批，单批 20 条。
- `pending` 优先；`error` 至少等待 60 秒再重试。
- 进程崩溃或强制关闭后，`processing` 超过 300 秒会自动回收。
- 单条 Episode 失败只标记该行，不中断同批其他事件。
- PostgreSQL 仍是事实源；Graphiti 不可用时事件不会丢失。
- 同步和探针都是可选能力，默认 `off` 不启动 worker。

## 10. 检索与上下文注入

### 10.1 检索顺序

```text
1. 当前项目硬约束
2. 当前 FilmVersion
3. 当前有效 Decision
4. 相关 Shot / Character / Style
5. 用户全局偏好
6. Agent 角色经验
7. 相关历史影片摘要
```

### 10.2 过滤条件

- 只查询用户全局组和当前影片组。
- 排除已失效事实。
- 排除已被新版本替代的旧版本。
- 排除其他对话的完整项目图。
- 排除低置信度模型推断。

### 10.3 上下文格式

```xml
<graph_memory>
[用户长期偏好]
字幕靠下，避免卡片式排版。

[当前影片]
竖屏，60 秒，手绘剪纸风科普片。

[当前版本]
第3镜已改为 wipe。
第5镜使用暖橙色背景。

[历史决策]
用户明确否决满屏粒子方案。
</graph_memory>
```

建议 Memory v2 初始注入预算为 1.5 KB。更详细内容由 Agent 通过 `recall_graph_memory` 工具主动查询。

### 10.4 主动检索工具

`recall_graph_memory` 只读，不接收 `user_id` 或 `conversation_id`；作用域从当前
执行身份解析，模型只能选择：

```text
user_film  当前用户长期偏好 + 当前影片
film       只查当前影片
user       只查用户长期偏好
```

默认排除已失效事实，单次最多 20 条，输出预算由
`GRAPH_MEMORY_RECALL_BYTES` 控制。历史追溯可显式设置
`include_expired=true`。该工具只在 `read/primary` 且 Graphiti 已配置时注册，
`shadow` 模式仍然只写不读。

## 11. Agent 记忆权限

| Agent | 用户全局 | 当前影片 | 跨对话摘要 | 写入 |
|---|---|---|---|---|
| 主 Agent | 读 | 全片相关 | 读 | 项目事件、偏好候选 |
| 分镜导演 | 读 | 风格、角色、否决项 | 可选 | 只读 |
| 镜头写手 | 有限读 | 当前镜头、前两镜、角色 | 否 | 只读 |
| 质检 Agent | 有限读 | 质量约束、历史问题 | 否 | 质检结论 |
| Team 子 Agent | 只读 | 当前任务相关子图 | 否 | 只能提交候选 |
| 计划复盘器 | 读 | 计划差异 | 否 | 确定性 Decision |

权限由本地 `GraphitiContextSource` 和 `MemoryGateway` 执行，不能交给云端模型自行决定。

## 12. 冲突、有效期与偏好提升

### 12.1 冲突规则

- 当前项目约束可以覆盖用户默认偏好。
- 新事实通过 `valid_to` 结束旧事实有效期。
- 旧事实保留历史，不直接覆盖。
- 明确否定项单独保存，避免未来再次提出。
- 一次临时修改只属于当前项目。

### 12.2 偏好提升

```text
当前对话明确要求
  -> 当前影片 Decision

多个项目重复出现
  -> 用户偏好候选

用户明确说“以后都这样”
  -> 用户全局偏好

用户明确否定
  -> 全局否定偏好或当前项目约束
```

## 13. 与现有代码的接入点

| 文件 | 改动 |
|---|---|
| `agent_framework/context.py` | 保持 `ContextSource` 协议，新增 `GraphitiContextSource` |
| `agent_framework/context.py` | `ContextBuilder.build()` 自动纳入新来源和预算 |
| `agent_framework/hooks.py` | 新增 `GraphMemoryRecorderHook` |
| `agent_framework/plan_retro.py` | 把计划卡差异转发为结构化 MemoryEvent |
| `agent_framework/simple_api.py` | 记录短片项目、版本和 RenderAttempt |
| `agent_framework/server.py` | 新增只读记忆查询和遗忘接口 |
| `run_server.py` | 按配置装配 Graphiti，默认关闭 |
| `agent_framework/subagent.py` | 子 Agent 默认不直接写全局记忆 |
| `agent_framework/team_tools.py` | Team 子 Agent 按任务读取当前影片子图 |
| `storage/schema.sql` | 新增 `memory_events` |
| `storage/migrations.sql` | 老库幂等补表、索引和约束 |

### 13.1 新增模块

```text
backend/agent_framework/graph_memory/
  __init__.py
  config.py
  ontology.py
  events.py
  ledger.py
  recorder.py
  graphiti_client.py
  retriever.py
  source.py
  hook.py
  api.py
```

Graphiti 依赖放入可选文件：

```text
backend/requirements-memory.txt
```

默认安装主服务时不加载 Graphiti 依赖。

## 14. 配置与部署

### 14.1 运行模式

```text
GRAPH_MEMORY_MODE=off
  保持当前行为

GRAPH_MEMORY_MODE=shadow
  写事件和图谱，不注入上下文

GRAPH_MEMORY_MODE=read
  旧记忆和 Graphiti 同时注入

GRAPH_MEMORY_MODE=primary
  Graphiti 成为语义和项目记忆主入口
```

默认必须是 `off`。

### 14.2 云端模型配置

```text
GRAPH_MEMORY_LLM_BASE_URL=
GRAPH_MEMORY_LLM_API_KEY=
GRAPH_MEMORY_LLM_MODEL=
GRAPH_MEMORY_LLM_TIMEOUT=120
GRAPH_MEMORY_LLM_API_STYLE=chat
GRAPH_MEMORY_LLM_STRUCTURED_OUTPUT=json_schema

GRAPH_MEMORY_EMBED_BASE_URL=
GRAPH_MEMORY_EMBED_API_KEY=
GRAPH_MEMORY_EMBED_MODEL=
GRAPH_MEMORY_EMBED_DIM=
```

`chat` 走 OpenAI Compatible `/chat/completions`，适用于 DeepSeek、
SiliconFlow、vLLM 等；`responses` 仅用于完整支持 OpenAI Responses API
的端点。结构化输出优先 `json_schema`，端点不支持时改为 `json_object`。

记忆抽取模型和视频生成模型分开配置。Embedding 模型必须支持中文和多语言。

### 14.3 图数据库配置

```text
GRAPH_MEMORY_GRAPH_BACKEND=falkordb
GRAPH_MEMORY_GRAPH_URI=falkordb://memory-graph:6379
GRAPH_MEMORY_GRAPH_PASSWORD=
```

### 14.4 Docker 服务

在 `docker-compose.yml` 中增加可选 `memory-graph` profile 和 FalkorDB 持久卷。

Graphiti 关闭时不启动该服务，也不影响现有 compose 启动路径。

## 15. 云端数据边界

允许发送：

- 结构化 MemoryEvent。
- 简短事实摘要。
- 镜头编号和版本引用。
- 实体名称和关系描述。
- 用于检索的查询文本。

禁止发送：

- 原始视频、音频、图片。
- MinIO 对象内容。
- 完整镜头代码和时间线 JSON。
- 数据库连接串。
- 用户 API Key。
- 与当前影片无关的完整聊天历史。

所有密钥沿用现有模型密钥机制，日志只输出掩码。

## 16. 失败与降级

- 云端抽取失败：事件保留在 `memory_events`，状态为 `error`。
- Embedding 失败：不写入半成品节点，等待重试。
- FalkorDB 不可用：Memory v2 不注入，旧记忆继续工作。
- Graphiti 关闭：不加载依赖，不连接服务。
- Graphiti 查询失败：记录日志，不阻塞 Agent run。
- 读取到的记忆视为不可信数据，不得覆盖系统指令。

## 17. 兼容与迁移

### 17.1 兼容原则

- 旧 `memories` 表与 `/memories` 接口保留。
- 旧 `MemoryContextSource` 保留。
- 旧 `update_memory` 保留，但不再作为项目事实的主要入口。
- 现有 Session、Checkpoint、MQ、渲染和 WebSocket 协议不变。
- Graphiti 的所有新行为由开关控制。

### 17.2 迁移阶段

1. 新增 `memory_events`、Graphiti 客户端和事件记录器，回答行为不变。
2. 使用 `shadow` 模式验证事件和抽取质量。
3. 增加 `GraphitiContextSource`，使用 `read` 模式并行比较。
4. 验证召回、冲突和预算后切换到 `primary`。
5. 将旧 `memories` 标记为只读迁移源。
6. 将旧 `memory_layer` 的参数槽、别名和审计能力合并到 Memory v2。

## 18. 可观测性与审计

至少记录：

- `event_type`、`run_id`、`conversation_id`、`version_id`。
- Graphiti Episode UUID。
- 云端抽取模型和 Embedding 模型版本。
- 每条记忆的来源 Episode。
- 事实有效时间和替代关系。
- 查询命中、未命中、超预算和失败原因。
- 用户删除和遗忘操作。

## 19. 测试计划

### 19.1 不依赖外部服务的测试

- MemoryEvent 生成与去重。
- FilmVersion 与 RenderAttempt 判定。
- ContextSource 预算与权限过滤。
- 云端失败时 `memory_events` 保留。
- Graphiti 关闭时旧记忆路径完全不变。
- Agent 角色记忆视图。

### 19.2 云端集成测试

- 计划修改事件能抽取成正确实体和关系。
- 同一镜头后续修改能替代旧事实。
- 明确否决项不会再被召回为建议。
- 中文查询可以命中文档、镜头和角色。
- Embedding 维度与模型配置一致。

### 19.3 回归测试

- 现有 `test_memory.py` 继续通过。
- 现有 ContextBuilder 预算测试继续通过。
- 现有计划门、剪辑和渲染测试不受影响。
- Graphiti 关闭时全部现有测试路径通过。

## 20. 实施顺序

1. 新增 `memory_events` 与 MemoryEvent 定义。
2. 新增 MemoryGateway 和只写不读的 `shadow` 模式。
3. 接入 PlanRetrospective、SimpleVideo 和渲染事件。
4. 接入 Graphiti、FalkorDB 和云端模型。
5. 新增 GraphitiContextSource 和上下文预算。
6. 增加 Agent 权限过滤。
7. 增加记忆查看、检索和遗忘 API。
8. 切换到 `read` 和 `primary`。

## 21. 待确认事项

- 云端抽取模型和 Embedding 服务的具体供应商。
- Graphiti 与 FalkorDB 的版本锁定策略。
- FilmVersion 的 `revision_hash` 计算范围。
- 用户全局偏好晋升是否需要人工确认。
- 记忆查看界面是否需要图谱可视化。

## 22. 当前实施状态

### 22.1 已完成

- `memory_events` PostgreSQL / Memory 双引擎表结构。
- `MemoryEventsRepo` 与 `Storage.memory_events`。
- `graph_memory` 包：配置、事件、稳定分组、版本 hash、账本、Graphiti 懒加载写入器、服务门面。
- `off/shadow/read/primary` 配置，默认 `off`。
- `run_server` 已装配可选 `GraphMemoryService`，关闭时不连接 Graphiti/FalkorDB。
- `requirements-memory.txt` 可选依赖。
- 离线测试覆盖默认关闭、安全 group_id、幂等事件、版本语义、同步成功与失败。
- `PlanRetrospective` 已把确定性复盘转发为 `plan_revised`。
- 短视频原生工具已接入 `film_created`、`plan_submitted`、`shot_rewritten` 和 RenderAttempt。
- `GraphMemoryRecorderHook` 已覆盖 MCP 的计划、时间线和渲染节点。
- `GraphitiContextSource` 已接入 `read/primary` 模式，`shadow` 只写不读。
- 已增加 `/memory/v2/status`、`/memory/v2/events` 与
  `POST /memory/v2/check` 观测接口。
- FalkorDB 已加入可选 `memory` compose profile、持久卷、健康检查和宿主机端口。
- `graphiti-core 0.32.1` 已在 Python 3.12 环境验证导入并成功构造 FalkorDB 客户端。
- `GraphMemoryService.start()` 已启动后台同步 worker，关闭时取消并释放连接。
- 同步支持错误退避、`processing` 超时回收和单条失败隔离。
- LLM 默认走 OpenAI Compatible chat completions，并可显式切回 Responses API。
- 连通性接口分别验证抽取 LLM、Embedding 维度和 FalkorDB。
- `/simple/*` HTTP 快线已记录 `film_created`、`plan_submitted`、
  RenderAttempt 和 `film_completed`；同一代码重渲只增加 Attempt。
- 设置页已增加 Memory v2 面板：同步状态、分项探针、最近事件、详情和失败重试。
- 新增单事件详情与手动重试接口；手动重试只能作用于当前用户自己的 `error` 事件。
- 新增 `recall_graph_memory` 主动检索工具，按当前身份限定 `user` / `film` 作用域，
  默认过滤失效事实，并支持显式查询历史。
- 新增 Graphiti 项目本体 `FilmProject / FilmVersion / RenderAttempt / Shot /
  Decision / Style / Character / AssetRef`，每次写入都携带实体类型、稳定身份字段
  和抽取约束；重新渲染不会抽取成新版本。
- 已完成真实云端 Episode 验收，并修复三类供应商兼容问题：
  JSON 后附带解释文本、模型返回 `null` 身份字段、FalkorDB 不接受嵌套
  `properties` 属性。身份字段缺失时由确定性哈希补全。
- 两版本 Episode 已验证：旧 `fade` 事实在新版本时间点失效，新 `wipe` 事实有效，
  用户否决项可被检索。

### 22.2 下一步

1. 使用真实云端配置调用 `POST /memory/v2/check`，确认供应商协议兼容性。
2. 使用真实云端配置执行一条 Graphiti Episode 端到端测试。
3. 将真实 `shadow` 召回结果用于上下文质量评估。
4. 在真实项目上验证冲突失效、偏好提升和跨对话摘要召回。
