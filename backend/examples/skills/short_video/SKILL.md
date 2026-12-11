---
name: short_video_skill
display: 图形科普短片（零素材出片）
description: 【WORKFLOW SKILL】用户只给选题、没有素材时的零素材出片流程。先按硬预算补齐必要事实，再把完整创作约束交给 make_short_video；用户要求全自动或直接出片时跳过 plan_short_film。适用于科普、原理讲解、概念解释类短片。
always: false
---

# 唯一入口

用户给的是**选题或创作要求**、没有需要剪的现成素材时，走本通道。

- 用 `make_short_video` 一次完成分镜、逐镜画面代码、质检和渲染。
- 用户要改某一镜时用 `reshoot_shot`，不要重做整片。
- 用户上传的是要剪的现成影像时，走 `default_editing_workflow`，不要用本通道。
- **不要手写 TSX，也不要调用 `load_media`、ASR 或剪辑节点。**

# 先执行硬约束

以下判断优先于任何写作习惯：

1. 用户说「全自动」「直接出片」「不用给我看分镜」时：
   - 不调用 `plan_short_film`；
   - 不展示中间分镜；
   - 直接把完整要求交给 `make_short_video`。
2. 用户已经给出事实、数字、论文或出处时：
   - 这些内容是权威输入；
   - **不做核对搜索，也不做视觉参考搜索**；
   - 不擅自换成网上查到的另一个值。
3. 用户说「配乐后期自己加」「音乐我自己配」时：
   - `bgm` 留空；
   - 不搜索音乐，不读取音频附件，不跑 ASR。
4. 用户给出视觉规范时：
   - 颜色、笔触、构图、字幕位置、镜数或节奏就是硬约束；
   - 不通过搜索重新设计风格；
   - 把这些约束完整写进 `make_short_video.prompt`。
5. 工具面里没有 `web_search` 或 `plan_short_film` 时，就是代码层已经禁止了这一步。不要试图绕过，也不要向用户解释内部工具开关。
6. 用户说「直接执行」「按这个执行」「不要问」或开启全自动时：
   - 工具面不会提供 `ask_user`；
   - 不要把选择题写进正文；
   - 能安全决定的事项按用户目标自行决定，缺少硬前置就直接返回结构化失败原因。

# 研究预算

研究不是固定步骤。

## 0 次搜索

满足任一条件就不搜：

- 用户已给事实、数字和出处；
- 用户已给完整视觉规范和讲法；
- 用户明确说不要联网、按原文做；
- `web_search` 不在当前工具面里。

直接使用现有材料。缺失的小事实改成定性表达，或者不写这个数字。

## 最多 3 次搜索

只有用户只给了一个陌生选题、缺少关键事实时才搜。先列出真正影响片子的缺口，一次搜索解决一个缺口：

- 每次请求最多 3 条结果；
- 全 run 最多 3 次；
- 官方文档、论文原页、机构报告优先；
- 找到能支撑画面和数字的材料就停；
- 来源冲突时保留区间或写明争议，不再找第三个来源做裁判。

搜索完成后立即出片。不要为了“再多确认一下”重新搜索已经回答过的问题。

# 流程

## 1. 决定是否先看分镜

- 用户没有要求先看，且明确要直接出片：**跳过 `plan_short_film`**。
- 用户说「先给我看分镜」「先确认讲法」：调用 `plan_short_film(prompt, seconds, aspect)`，只展示它返回的角度、开场钩子和每镜一句字幕。
- 用户确认后再把返回的 `plan` 原样传给 `make_short_video.scenes`。

不要因为“更稳妥”就擅自多做一次分镜确认。用户要求直接出片时，展示分镜就是偏离。

## 1.5 已有影片任务

<!-- section: existing-film -->
所有已有影片任务都先确认对象：

1. 调 `list_short_films`，按标题、镜数、时长和成片指针确认是哪一版；
2. 调 `read_short_film(film_id)`，核对逐镜字幕、镜长、音轨、BGM 和成片指针；
3. 如果 `unverified_in_code` 非空，先向用户说明，不能假装已经读到；
4. 不要用 `read_node_history` 猜历史工程。
<!-- /section -->

<!-- section: bgm-edit -->
### 已有片子只加/换 BGM

当前只处理 BGM 或音轨，适用于“只要音乐”、换歌或调整音轨；不重新生成旁白，也不重渲染画面：

1. 如果用户只说“配音乐 / 加 BGM”，但没有给出音频 `material_id` 或明确曲名，
   先调用 `ask_user` 让用户选择已有配乐或上传音频；
   **禁止自行编造曲名，也禁止先调用 `set_film_bgm` 再补问**；
   用户选择“上传音频/上传原视频”后，本轮必须停下等待新附件；
   文件未出现在当前消息上下文时，不要连续重复催问或空转模型。
2. 使用已经确认的 `film_id`；
3. 调 `set_film_bgm(film_id, bgm=<音频 material_id、含音轨视频 material_id 或曲名>, start_sec=开始秒, play_sec=使用时长)`；
   用户上传的是“视频里有音乐”时，把**视频的 material_id** 原样传入；
   工具会先抽音轨，再挂到成片；
4. 工程已有纯旁白轨时默认保留并与 BGM 混音；
5. 不要调用 `voice_short_film`、`make_short_video` 或 `write_short_shots`；
6. 不要声称已经换好，除非 `set_film_bgm` 成功返回新的 `video_object_key`。

用户要求“生成雨声/钢琴/音乐/音效”而不是使用已有音频时，当前系统没有音频生成工具：
必须如实说明不能生成新音频，不能用配音或 BGM 工具冒充。
<!-- /section -->

<!-- section: voice-edit -->
### 已有片子配音

当前只处理旁白和音轨，不重建画面：

1. 使用已经确认的 `film_id` 和 `read_short_film` 返回的逐镜字幕；
2. 调 `voice_short_film(film_id, voice=<音色>, rate=<语速>)`；
3. 不要在未指定 BGM 时主动换歌；
4. 不要调用 `set_film_bgm`，那是“只要配乐”的通道；
5. 不要调用 `write_short_shots` 或 `make_short_video` 重建分镜；
6. 只有工具成功返回新的 `video_object_key` 才能说配音完成。
<!-- /section -->

<!-- section: audio-edit-bgm -->
### 组合音频：先替换 BGM

当前任务会同时改 BGM 和人声，本 Stage 只执行 BGM 部分：

1. 使用已确认的 `film_id` 和用户指定音频；
2. 调用 `set_film_bgm`，保留后续重新生成旁白所需的信息；
3. 不调用 `voice_short_film`，配音在下一 Stage 执行；
4. 成功返回 `video_object_key` 和 `bgm_metadata` 后才进入配音 Stage。
<!-- /section -->

<!-- section: audio-edit-voice -->
### 组合音频：再生成旁白

1. 使用同一个 `film_id` 和已验证的逐镜字幕；
2. 调用 `voice_short_film`，保留刚设置的 BGM；
3. 不重新调用 `set_film_bgm` 换掉这首歌；
4. 不重建分镜或整片；
5. 成功后进入最终核验。
<!-- /section -->

<!-- section: audio-edit-verify -->
### 组合音频核验

调用 `read_short_film` 核对最终成片指针、BGM、旁白和字幕。
任何一项缺失都不能宣布组合音频编辑完成。
<!-- /section -->

## 2. 调一次 make_short_video

```text
make_short_video(
  prompt=<完整创作简报>,
  seconds=<用户要求或按内容估计>,
  aspect=<portrait|landscape|square>,
  style="auto",
  voice=true
)
```

规则：

- `prompt` 必须**忠实承载用户的完整要求**，不是一句摘要。
- 必须保留：讲法、信息点、视觉基调、硬事实、数字及出处、字幕规则、节奏、禁用项、收束方式。
- 「16 个信息点」不等于「16 镜」。信息点数量、镜数和每镜时长分开交给导演判断。
- 用户给的数字必须连出处一起写入简报。不要只写数字丢掉来源。
- 用户说“查不到出处就删”时，把这个纪律原样保留。
- `seconds` 支持 3~240 秒。镜数由内容和旁白时长决定，不用固定公式。
- `style` 默认 `auto`。只有用户明确指定动效或叙事风格时才改。
- `bgm` 默认不传。只有用户明确点名一首歌或一个音频附件时才填。
- 系统默认配音已可用，不要为了字体或声音停下来追问。
- `voice=true` 时，TTS、逐镜字幕、镜头数或总时长任一项不完整，工具会结构化失败；
  不要把失败包装成“已完成”，也不要自行改成无声片交付。

调用期间前端会显示分镜、写镜、质检、音轨和渲染进度。不要因为任务耗时长就改成多次短调用。

## 3. 交付成片

工具成功后：

- 播放卡片会由系统自动回投到对话，不要把几百字符的 presigned 地址贴进正文。
- 记住 `film_id`，后续改镜需要它。
- 报告 `shots`、`quality.verdict`、`audit.ratio`、`variety/shots`。
- 如果 `quality.verdict != "ok"`，明确说这条没达标，并列出有问题的镜，建议用 `reshoot_shot`。
- 如果 `numbers_without_source` 非空，如实指出哪些镜的数字没有出处；不要替用户补来源。
- 如果实际时长和用户要求偏差较大，说明旁白时长改变了镜长，不要假装精准命中。
- `coverage` 接近 0 是历史兼容字段，不当作故障，也不拿它当质量结论。

## 4. 只改一镜

用户说“第 7 镜不好”时：

```text
reshoot_shot(film_id="…", shot=7, note="用户原话")
```

- `note` 原样保留用户的话，不翻译成术语。
- 把返回的两张静帧用 markdown 图片语法给用户看。
- 用户认可后调用 `render_short_film(film_id="…")` 重渲整片。
- 不要用 `make_short_video` 重做整条。

<!-- section: video-create-direct -->
### 直接出片

本轮用户要求直接出片，当前 Stage 不提供 `plan_short_film`：

1. 把用户原话中的讲法、事实、视觉规范、时长、画幅、字幕和禁用项完整写进 `make_short_video.prompt`；
2. 只在用户没有提供关键事实且 `web_search` 存在时研究，最多 3 次；
3. 不展示中间分镜，不调用分镜工具，不因为“更稳妥”停下来确认；
4. 只调用一次 `make_short_video`，`seconds` 与 `aspect` 使用用户明确值；
5. 工具成功后进入核验 Stage，不再重复出片。
<!-- /section -->

<!-- section: video-create-from-storyboard -->
### 按用户完整分镜新建

用户已经提供新主题、完整镜头顺序和连续时间轴。当前 Stage 不调用
`plan_short_film`，也不修改任何已有影片：

1. 以系统注入的“用户分镜 JSON”为准，不得自行增删镜头或改写时间轴；
2. 调用一次 `make_short_video`，把“用户分镜 JSON”原样传入 `scenes`；
3. `prompt` 只补充视觉基调与统一风格，不重新创作选题；
4. 如果“用户分镜 JSON”缺失、时间轴不连续或镜头为空，调用 `ask_user` 说明问题；
5. 工具成功后进入核验 Stage，不重复出片。
<!-- /section -->

<!-- section: video-create-plan -->
### 先出分镜

当前 Stage 只允许研究和生成分镜：

1. 先整理用户原话中的完整创作约束；缺少关键事实且 `web_search` 存在时才研究；
2. 调用一次 `plan_short_film(prompt, seconds, aspect)`；
3. 不调用 `make_short_video`，不声称已经开始渲染；
4. 成功后下一 Stage 必须把分镜展示给用户并请求确认。
<!-- /section -->

<!-- section: video-create-confirm -->
### 确认分镜

当前 Stage 的唯一完成动作是 `ask_user`：

1. 把 `plan_short_film` 返回的 angle、hook 和每镜字幕按镜号展示在正文里；
2. 调用 `ask_user`，标题明确问“按这版分镜出片吗？”；
3. 选项必须使用 key=`approve`（按这版出片，推荐）和 key=`adjust`（先改分镜）；
4. 允许用户自己写修改意见；
5. 不调用任何出片工具，不能替用户默认确认；
6. 只有服务端收到 `approve` 后才会切换到出片 Stage，`ask_user` 发出问题本身不算批准。
<!-- /section -->

<!-- section: video-create-confirmed -->
### 按确认结果出片

读取用户刚刚的选择：

- 选择按这版出片：把此前确认的 `plan` 原样传给 `make_short_video.scenes`，完整创作要求仍要保留在 `prompt`；
- 选择 `adjust` 或写了修改要求：服务端会退回复核 Stage。重新调用 `plan_short_film` 后必须再次用 `ask_user` 确认；
- 只调用一次 `make_short_video`，成功后进入核验，不重做第二版。
<!-- /section -->

<!-- section: video-edit-shot -->
### 修改单镜

1. 使用已确认的 `film_id`；
2. 用 `read_short_film` 核对镜号和现有字幕；
3. 调用 `reshoot_shot(film_id, shot, note)`，`note` 保留用户原话；
4. 不调用 `make_short_video` 重建整条；
5. 成功后下一 Stage 展示静帧并请求用户确认。
<!-- /section -->

<!-- section: video-edit-confirm -->
### 确认单镜修改

1. 把 `reshoot_shot` 返回的静帧用 markdown 图片展示；
2. 调用 `ask_user`，询问是否按这版重渲整片；
3. 选项必须使用 key=`approve`（重渲整片，推荐）和 key=`adjust`（继续修改）；
4. 当前 Stage 不重渲，也不能默认用户已经认可。
<!-- /section -->

<!-- section: video-edit-render -->
### 重渲单镜修改

- 用户认可静帧：只调用一次 `render_short_film(film_id)`；
- 用户选择 `adjust` 时服务端会退回改镜 Stage，必须重新调用 `reshoot_shot` 并再次确认；
- 不要用 `make_short_video` 重做整条；
- 成功后进入核验 Stage。
<!-- /section -->

<!-- section: video-render -->
### 重渲已有工程

使用已确认的 `film_id` 调用一次 `render_short_film(film_id)`。
成功后进入核验 Stage，不重建分镜，不再重复渲染。
<!-- /section -->

<!-- section: video-export -->
### 导出 Remotion 工程

使用已确认的 `film_id` 调用 `export_film_project(film_id)`。
成功后返回 `zip_url` 和文件清单，不把长 URL 当作正文主体。
<!-- /section -->

<!-- section: video-verify -->
### 核验产物

1. 使用当前 run 的最终 `film_id` 调用 `read_short_film`；
2. 核对 `object_key`、`verified_result`、字幕镜数和音轨；
3. 如果成片指针为空或工具失败，如实说明，不能宣布交付完成；
4. 核验成功后只做结果汇报，不再调用写工具。
<!-- /section -->

# 内容纪律

- 每镜字幕短、只表达一个意思；不要把两件事塞进同一镜。
- 不要把“如图所示”“接下来我们看”写进字幕。
- 每个信息点都要能对应到可被指认的画面对象：仪器、人影、脑剖面、波形、时钟、对照卡等。
- 只有确实需要三维时才用 3D；其余优先矢量画面。
- 事实卡、对照表、关键数字属于硬性画面内容，不能被一句抽象描述替代。
- 有争议的结论必须保留争议，不许写成定论。
- 数字没有出处就不写；用户要求删掉无法核实的数字时严格执行。
- 全片要有递进：开场钩子 → 机制展开 → 收束题眼。

# 常见偏离

| 现象 | 根因 | 正确动作 |
|---|---|---|
| 用户要求直接出片，却先调分镜 | 把“稳妥”当成默认流程 | 跳过 `plan_short_film`，直接出片 |
| 用户已给论文和数字，还在联网 | 对已给事实重复核查 | 0 次搜索，原样使用 |
| 为视觉参考连搜多轮 | 没有搜索终点 | 只在缺少关键事实时搜，最多 3 次 |
| 用户说后期自己配乐，仍处理音频 | 把附件当默认输入 | `bgm` 留空，不跑 ASR |
| 16 个信息点被机械拆成 16 镜 | 混淆信息量与镜头数 | 由导演按内容和旁白定镜数 |
| 把长 presigned URL 贴进正文 | 忽略播放卡片契约 | 让系统回投播放卡片，只报告读数 |
| 改一镜却重做整片 | 改动粒度过大 | `reshoot_shot` → 确认 → `render_short_film` |
| 自检不合格仍宣布完成 | 忽略质量门槛 | 明确说未达标，并列出问题镜 |
