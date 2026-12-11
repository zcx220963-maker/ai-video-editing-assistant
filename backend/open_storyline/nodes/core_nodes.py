"""真实剪辑节点（音视频团队侧实现，方案 A：ffmpeg + MoviePy + faster-whisper + edge-tts + VL）。

与主 Agent 侧 mock 的关系：节点名 / description / required_nodes（DAG 边）/ payload 契约
键与 ``agent_framework/video_editing.py`` 完全一致——主 Agent 端零改动，只是把
「假数据」换成「真处理」。所有阻塞调用（ffmpeg / whisper / MoviePy / 网络 IO）
一律经 ``asyncio.to_thread`` 离开事件循环；外部能力失败走**降级不失败**路径，
保证离线也能整链出片。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import random
import re
import uuid
from pathlib import Path
import os
from typing import Any
from collections.abc import Mapping

from agent_framework.orchestration import (
    ArtifactStore,
    BaseNode,
    NodeConfig,
    NodeRegistry,
    NodeState,
    _safe,
)
from agent_framework.prompts import read_prompts_file
from agent_framework.storage import Storage, StorageUnavailable, to_ref
from agent_framework.render_library import register_render

from .. import mediaops
from .. import timeline_edit as te
from ..mediaops import MediaError
from ..providers import ProviderError, Providers
from ..settings import Settings

logger = logging.getLogger(__name__)

# ── MoviePy 浮点边界兜底 ──────────────────────────────────────────
# subclipped(end_time) 在 end_time==clip.duration 时因浮点误差可能判越界。
# monkey-patch Clip.subclipped，把 end_time 钳到 duration - 1e-3，根治所有调用点。
_moviepy_patched = False
def _patch_moviepy_subclip():
    global _moviepy_patched
    if _moviepy_patched:
        return
    try:
        from moviepy.Clip import Clip as _Clip
        _orig = _Clip.subclipped
        def _safe(self, start=0, end=None):
            _dur = getattr(self, "duration", None) or 0
            if end is not None and _dur > 0 and float(end) >= _dur - 1e-6:
                end = _dur - 1e-3
                if float(end) <= float(start):
                    end = float(start) + min(1e-3, max(0.0, _dur - float(start)))
            return _orig(self, start, end)
        _Clip.subclipped = _safe
        _moviepy_patched = True
    except Exception:
        pass

TEMPLATE_FILE = Path(__file__).resolve().parent.parent / "data" / "templates.json"

TRANSITION_STYLES = ["fade", "fadeblack", "dissolve", "wipeleft", "slideup", "circleopen"]
TEXT_STYLES = ["subtitle_clean", "subtitle_bold", "花字_pop", "花字_neon"]
#: 每档字幕样式的 (默认字色, 描边色, 描边宽)。原先只有 subtitle_bold 改了描边，
#: 两档「花字」选了也和 clean 一模一样——模型在 text_rec 里认真选的是个假选项。
#: 字号不在这里改：字号与编辑器命中表算框共用 `subtitle_font_size`，两处必须一致。
TEXT_STYLE_LOOK = {
    "subtitle_clean": ("white", "black", 1),
    "subtitle_bold": ("white", "black", 2),
    "花字_pop": ("#FFD54A", "#1A1A1A", 4),
    "花字_neon": ("#7DF9FF", "#2A0A4A", 3),
}
#: 单条字幕的字数上限：caption 模式按 0.9 倍画宽自动折行，80 字大约三行。
#: 原先硬截 40 字，超出部分直接丢掉，成片里一句话说一半。
SUBTITLE_MAX_CHARS = 80


def _obj(desc: str, props: dict[str, Any] | None = None,
         required: list[str] | None = None) -> dict[str, Any]:
    """构造节点入参的 JSON Schema。

    ``required`` 必须与 ``process`` 里真正会 raise 的分支同源：本函数原先恒为 ``[]``，
    于是 21 个节点工具在 LLM 眼里「什么参数都不用传」，而服务端对
    ``load_media.material_ids`` / ``filter_clips.keep_clips`` / ``group_clips.custom_groups``
    / ``script_template_rec.template_id`` / ``transition_rec.custom_transitions``
    / ``text_rec.custom_styles`` 是硬报错的。模型从 schema 看不出必填 → 空参调用 →
    报错 → 多烧一轮重试。本地校验器（``tool.py``）也只查 required，同样拦不住。
    """
    return {"type": "object", "description": desc, "properties": props or {},
            "required": list(required or [])}


def load_templates() -> list[dict[str, Any]]:
    return json.loads(TEMPLATE_FILE.read_text(encoding="utf-8"))


def _template_ids() -> list[str]:
    """脚本模板的合法 id 列表——给 JSON Schema 当 enum 源。

    读不到就退成空列表（schema 里等同「无枚举」），绝不因为一个 data 文件缺失
    就让整个节点包 import 失败：那会把整个剪辑服务带下去。
    """
    try:
        return [str(t["id"]) for t in load_templates() if isinstance(t, dict) and t.get("id")]
    except Exception:  # noqa: BLE001 - 缺文件/坏 JSON 只影响枚举提示
        return []


def write_concat_list(path: Path, parts: list[Path]) -> Path:
    """写 ffmpeg concat 的列表文件——路径必须转义，否则整条兜底渲染路径必失败。

    concat 解复用器把 ``file '...'`` 里的反斜杠当**转义字符**：Windows 路径
    ``C:\\Users\\...\\000.mp4`` 会被吞成 ``C:Users...000.mp4``，ffmpeg 报

        Impossible to open 'C:Users...000.mp4'

    真机现场（本项目所在路径 "C:\\Users\\xu'zhi'cheng\\Desktop\\智能创作助手"）：
    ``render_mode=ffmpeg`` 与分段渲染这两条兜底路径 **100% 失败**，而 MoviePy 主路径
    一失败就会提示「改用简化渲染/分段渲染」——等于把用户引到两条死路上。
    报错文本又是天书，排查方向会被带偏到编解码上。

    规则：统一正斜杠（ffmpeg 在 Windows 上照样认），再把单引号按 concat 语法的
    ``'\\''`` 转义。这样纯 ASCII 路径、含空格路径、含单引号路径都能用。
    """
    lines = []
    for p in parts:
        s = str(Path(p).absolute()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{s}'")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


class StoryNode(BaseNode):
    """真实节点基类：注入 Settings/Providers/Storage，提供会话工作目录。

    构造签名：``StoryNode(cfg)``（文档写法）或 ``StoryNode(settings, providers,
    storage, ...)``（历史写法）——两种都收，见 R20。
    """

    def __init__(self, cfg: Any, *legacy: Any, **kw: Any) -> None:
        if not isinstance(cfg, NodeConfig):
            cfg = NodeConfig(cfg,
                             legacy[0] if legacy else kw.pop("providers", None),
                             legacy[1] if len(legacy) > 1 else kw.pop("storage", None))
        self.settings = cfg.settings
        self.providers = cfg.providers
        self.storage = cfg.storage
        super().__init__(**kw)

    def _work(self, state: NodeState, *dirs: str) -> Path:
        """本次产物的临时工作目录（只传目录段并全部 mkdir；文件名在调用处拼接）。

        落点是 storage.workspace 根下的 ``{session}/{artifact}``，整目录可随时丢弃：
        字节真相在对象存储里，这里只是渲染期的中转（spec §3.6）。
        """
        return self.storage.workspace.dir_for(state.session_id, state.artifact_id, *dirs)

    async def _local(self, state: NodeState, value: Any, *dirs: str) -> Path:
        """上游产物里的文件引用 → 本机可读文件（ ffmpeg/MoviePy 只吃本地路径）。

        引用是 `obj:对象键`，字节按需在运行时取回，所以持久化产物里没有工作区绝对路径：
        换实例、进程重启、工作区被回收都不影响旧产物重新出片。
        """
        return await self.storage.workspace.localize_ref(
            value, self._work(state, *dirs))

    async def _keep(self, state: NodeState, path: Path, stage: str) -> str:
        """节点自产文件（配音/转场/占位 BGM）→ 对象存储，返回写进 payload 的引用。"""
        return await self.storage.workspace.publish_derived(
            path, session_id=state.session_id, artifact_id=state.artifact_id,
            stage=stage)

    async def _capped(self, aw: Any, timeout: float | None = None) -> Any:
        """外部能力调用统一限时：卡死的第三方必须超时降级，不能冻住整条剪辑链。

        不传 timeout 用 caps.provider_timeout_sec；ASR 等按时长伸缩的调用点显式给值。
        """
        return await asyncio.wait_for(
            aw, timeout=timeout or self.providers.caps.provider_timeout_sec)


# --------------------------------------------------------------------------
# 输入阶段
# --------------------------------------------------------------------------

class SearchMediaNode(StoryNode):
    name = "search_media"
    display_name = "检索素材"
    # 2026-10-20 真机 run aa8c89717c93：用户说「配乐还用昨天那个」，模型按工具名
    # 理解成「素材库什么都能搜」，拿曲名连搜 6 轮；这个节点当时写死 `kinds=("video",)`，
    # 每轮都回 `found: []`，同参重复闸拦下后模型仍原地重试，最后停滞守卫收口。
    # 现在 kinds 可传，空结果也点明「只搜了视频」——失败要说清失败在哪，模型才换得动。
    # 配乐其实不必检索：`make_short_video` 的 `bgm` 收曲名/素材 id。
    description = ("在素材库中检索素材（用户未上传时使用）。默认只搜视频；"
                   "找配乐传 kinds=['audio']，找图片传 kinds=['image']。"
                   "配乐也可以不检索，直接在 make_short_video 的 bgm 里写曲名。")
    input_schema = _obj("检索关键词", {
        "query": {"type": "string"},
        "kinds": {"type": "array",
                  "items": {"type": "string",
                            "enum": ["video", "audio", "image"]},
                  "description": "要搜的素材类型；缺省 ['video']。"},
    })

    async def process(self, state, inputs):
        query = str(inputs.get("query") or state.user_request or "").strip()
        raw = inputs.get("kinds")
        if raw is None:
            raw = inputs.get("kind")          # 模型常写成单数
        if isinstance(raw, str):
            raw = [raw]
        kinds = tuple(k for k in (raw or [])
                      if k in ("video", "audio", "image")) or ("video",)
        rows = await self.storage.materials.search(
            state.user_id, query, conv_id=state.conversation_id or None,
            kinds=kinds, limit=20)
        # 用户说「配乐还用来昨天那个」时，模型拿曲名调的是这个工具，而它缺省只搜视频，
        # 于是每轮都拿到 `found: []`。这里**不要求模型先学会 kinds**：曲名里有音乐词
        # 且视频没命中时，自动回落搜一次音频，并把回落事实写回执。返回更多类型不会
        # 误导下游——模型仍然自己决定用哪一条（见「堵死比白烧更坏」）。
        fell_back = False
        if not rows and kinds == ("video",) and any(
                w in query.lower() for w in ("曲", "歌", "音乐", "配乐", "音频",
                                             "音轨", "bgm", "mp3", "ost")):
            rows = await self.storage.materials.search(
                state.user_id, query, conv_id=state.conversation_id or None,
                kinds=("audio",), limit=20)
            if rows:
                kinds = ("audio",)
                fell_back = True
        out: dict[str, Any] = {
            "found": [{"material_id": r["id"], "filename": r["filename"],
                       "kind": r["kind"], "duration": r["duration_sec"]}
                      for r in rows],
            "source": "materials",
            "kinds": list(kinds),
        }
        if fell_back:
            out["hint"] = ("视频没命中，这次按曲名回落搜了音频。配乐也可以不检索，"
                           "直接在 make_short_video 的 bgm 里写曲名。")
        elif not rows and kinds == ("video",):
            out["hint"] = ("这次只搜了视频。找配乐用 kinds=['audio']，找图片用 "
                           "kinds=['image']；也可以不检索，直接在 make_short_video 的 "
                           "bgm 里写曲名，渲染前会按文件名解析。")
        return out


class LoadMediaNode(StoryNode):
    name = "load_media"
    display_name = "素材入库"
    description = "加载素材，得到时长等基础信息与初始 clips（固定步骤）"
    input_schema = _obj("素材 material_id 列表（来自消息附件或 search_media 结果）",
                        {"material_ids": {"type": "array", "items": {"type": "string"}}},
                        required=["material_ids"])

    async def process(self, state, inputs):
        ids = [str(x) for x in (inputs.get("material_ids")
                                or state.flags.get("material_ids") or [])]
        if not ids:
            src = inputs.get("search_media") or {}
            ids = [str(m["material_id"]) for m in src.get("found", [])
                   if isinstance(m, dict) and m.get("material_id")]
        if not ids:
            raise ValueError("load_media：没有 material_ids（请先 search_media 或随消息附件传入）")
        # LLM 可能从 MinIO 对象路径（mat-xxx-n.mp4）提取带 -n 后缀的 ID，
        # 实际素材 ID 不带 -n（mat-xxx）。统一去掉 -n 后缀避免查不到。
        ids = [m[:-2] if m.endswith("-n") else m for m in ids]
        got, denied = await self.storage.materials.resolve(
            ids[:20], user_id=state.user_id, conv_id=state.conversation_id or None)
        media: list[dict[str, Any]] = []
        clips: list[dict[str, Any]] = []
        unreadable: list[str] = []
        audio_only: list[str] = []
        for row in got:
            ref = to_ref(row["object_key"])
            try:
                local = await self._local(state, ref, "material")
                info = await asyncio.to_thread(mediaops.probe, local)
            except (MediaError, OSError, TimeoutError, StorageUnavailable):
                unreadable.append(row["id"])       # 字节坏了：跳过这条，不毁整链
                continue
            if info["width"] == 0 or info["height"] == 0:
                audio_only.append(row["id"])        # 纯音频（如 BGM mp3）：不进画面轨
                continue
            info["id"] = f"m{len(media)}"
            info["material_id"] = row["id"]
            info["object_key"] = row["object_key"]
            info["filename"] = row["filename"]
            # path 是引用而不是本机路径：payload 会被写进 artifacts 表并随分叉复制，
            # 绝对路径在那时候已经指向别处（或什么都不指向）。
            info["path"] = ref
            media.append(info)
            clips.append({
                "id": info["id"], "material_id": row["id"],
                "object_key": row["object_key"], "filename": row["filename"],
                "path": info["path"],
                "start": 0.0, "end": info["duration"],
                "duration": info["duration"],
                "width": info["width"], "height": info["height"],
                "fps": info["fps"], "has_audio": info["has_audio"],
            })
        if not media:
            raise ValueError(
                f"load_media：{len(ids)} 个 id 没有一个能读出可用视频"
                f"（越权/不存在 {len(denied)} 个，读不出 {len(unreadable)} 个，"
                f"纯音频 {len(audio_only)} 个）")
        out: dict[str, Any] = {"media": media, "clips": clips}
        if denied:
            out["skipped_unauthorized"] = denied   # spec §5 步骤 10：越权只跳过并回报
        if unreadable:
            out["skipped_unreadable"] = unreadable
        if audio_only:
            out["skipped_audio_only"] = audio_only
        return out


# --------------------------------------------------------------------------
# 素材处理层
# --------------------------------------------------------------------------

class SplitShotsNode(StoryNode):
    name = "split_shots"
    display_name = "镜头切分"
    description = "按镜头把素材切成片段"
    required_nodes = ["load_media"]

    async def process(self, state, inputs):
        caps = self.settings.caps
        clips = inputs["load_media"]["clips"]

        async def _split_one(clip):
            src = await self._local(state, clip["path"], "material")
            ranges = await asyncio.to_thread(
                mediaops.scene_ranges, src, caps.scene_threshold,
                caps.min_shot_sec, caps.max_shot_sec, clip["end"] - clip["start"])
            return [{"id": f"{clip['id']}_s{j}", "path": clip["path"],
                     "start": round(clip["start"] + s, 3),
                     "end": round(clip["start"] + e, 3),
                     "duration": round(e - s, 3),
                     "width": clip["width"], "height": clip["height"],
                     "fps": clip["fps"], "has_audio": clip["has_audio"]}
                    for j, (s, e) in enumerate(ranges)]

        results = await asyncio.gather(*(_split_one(c) for c in clips))
        shots: list[dict[str, Any]] = []
        for part in results:
            shots.extend(part)
        return {"clips": shots, "shot_count": len(shots)}


class AsrNode(StoryNode):
    name = "asr"
    display_name = "语音转写"
    description = "语音识别：把素材声轨转写为带时间戳的文本段"
    required_nodes = ["load_media"]

    async def process(self, state, inputs):
        warnings: list[str] = []
        pcaps = self.providers.caps
        asr_key, asr_source = await self.providers.resolve_asr_key(state.user_id)

        async def _process_one(clip):
            if not clip.get("has_audio"):
                return [], []
            wav = self._work(state, "asr") / f"{clip['id']}.wav"
            try:
                src = await self._local(state, clip["path"], "material")
                await asyncio.to_thread(mediaops.extract_audio, src, wav)
            except (MediaError, StorageUnavailable) as e:
                return [], [f"{clip['id']}: 抽音失败 {e}"]
            try:
                audio_dur = float((await asyncio.to_thread(mediaops.probe, wav))["duration"])
            except MediaError:
                audio_dur = 0.0
            # ASR 单次调用的上限必须**夹在 MCP 传输超时之内**，否则服务端还在算、
            # 客户端已经超时放弃：那不只是白跑，还会让上层把它当失败处理。
            # 原先 max(provider_timeout, 60 + 1.5×音频秒) 是无上界的：音频 400s → 660s、
            # 600s → 960s、900s → 1410s，而 [local_mcp_server].timeout = 600s。
            # 于是「素材音频超过约 6 分 40 秒」必然客户端超时（历史上还会被 MCP 客户端
            # 当断线重发一次，整段再跑一遍）。留出 30s 余量给传输与序列化。
            _tool_timeout = float(getattr(self.settings.server, "timeout", 600) or 600)
            asr_ceiling = max(60.0, _tool_timeout - 30.0)
            asr_timeout = min(
                asr_ceiling,
                max(pcaps.provider_timeout_sec,
                    pcaps.asr_timeout_base_sec + audio_dur * pcaps.asr_timeout_per_audio_sec))
            if (pcaps.asr_timeout_base_sec
                    + audio_dur * pcaps.asr_timeout_per_audio_sec) > asr_ceiling:
                warnings.append(
                    f"{clip['id']}: 音频 {audio_dur:.0f}s，ASR 预算已夹到 "
                    f"{asr_timeout:.0f}s（传输上限 {_tool_timeout:.0f}s）；超长音频建议先分段。")
            try:
                if str(pcaps.asr_provider or "local").lower() == "local":
                    asr_call = asyncio.to_thread(self.providers.transcribe, wav)
                else:
                    asr_call = asyncio.to_thread(
                        self.providers.transcribe, wav,
                        api_key=asr_key, key_source=asr_source)
                segs = await self._capped(
                    asr_call, timeout=asr_timeout)
            except (ProviderError, TimeoutError) as e:
                return [], [f"{clip['id']}: ASR 降级 {type(e).__name__}: {str(e)[:120]}"]
            clip_segs = [{"clip": clip["id"], "text": s["text"],
                          "start": round(clip["start"] + s["start"], 3),
                          "end": round(clip["start"] + s["end"], 3)} for s in segs]
            return clip_segs, []

        clips = inputs["load_media"]["clips"]
        results = await asyncio.gather(*(_process_one(c) for c in clips))
        segments: list[dict[str, Any]] = []
        for segs, warns in results:
            segments.extend(segs)
            warnings.extend(warns)
        # 段 id：画面覆盖层按 id 锚定（见 resolve_overlay_anchors），不按手写的秒。
        # 在 gather **之后**编号，所以同一次转写的序号是稳定的。
        for n, seg in enumerate(segments):
            seg["id"] = f"asr-{n}"
        return {"asr_segments": segments, "warnings": warnings}


# --------------------------------------------------------------------------
# 修字闸：ASR 的错别字只有人能看出来，但「谁改的、改了哪句、时间动没动」必须机器记着
# --------------------------------------------------------------------------

_SUSPECT_FILLER = ("嗯", "啊", "呃", "哦", "唉", "那个", "就是说", "然后那个", "反正")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
_PUNCT = re.compile(r"[\s，。、！？；：,.!?;:…—–\-\"'\"“”‘’()（）\[\]{}]")


def _unit_count(text: str) -> int:
    """内容体量：中文逐字计、拉丁按词计。

    修字闸要比的是「改完还是不是同一句话」，字节数和 token 数都会骗人（改一个同音字，
    UTF-8 字节数会动三个），字数不会。
    """
    return len(_CJK.findall(text)) + len(_LATIN_WORD.findall(text))


def _suspect(text: str) -> str:
    """一段转写「大概还需要修」的启发式理由（空串=没可疑）。

    这不是判错别字——机器判不了。它只是给模型一张待办清单：这几句的形状像识别打结，
    你要不要顺手改一下。
    """
    body = _PUNCT.sub("", text)
    if not body:
        return "只有标点和空白，没有内容"
    if re.search(r"(.)\1{2,}", body):
        return "同一个字连着出现三遍以上，像识别打结"
    if any(m in text for m in ("听不清", "无法识别", "(?)", "（?）", "背景音", "杂音")):
        return "带着识别失败的占位说法"
    stripped = body
    for filler in _SUSPECT_FILLER:
        stripped = stripped.replace(filler, "")
    if not stripped:
        return "整段只有语气词"
    if len(stripped) * 3 < len(body):
        return "整段几乎全是语气词（要不要留个响嘴的停顿，是内容判断不是拼写判断）"
    return ""


class CorrectTranscriptNode(StoryNode):
    name = "correct_transcript"
    display_name = "转写修字"
    description = (
        "ASR 修字闸：只改文本，时间戳与段 id 一律不动。"
        "传 corrections=[{id, text}]，id 逐字取自 asr 返回的 asr_segments[].id。"
        "口播粗剪与字幕会自动采用修过的文本；画面覆盖层的锚点不受影响（id 没动）。"
    )
    required_nodes = ["asr"]
    require_explicit_call = True
    input_schema = _obj("转写修字", {
        "corrections": {
            "type": "array",
            "description": "修正项列表，每项 {id, text}；id 必须是 asr_segments[].id，"
                           "text 是改后的**整句**（同音字、专名、漏字），不要只传 diff",
            "items": {"type": "object"},
        },
    }, required=["corrections"])

    async def process(self, state, inputs):
        segs = inputs["asr"]["asr_segments"]
        corrections = inputs.get("corrections")
        if not corrections:
            raise ValueError(
                "correct_transcript 需要你传入 corrections（[{id, text}]）。"
                "先读 asr 的整份转写，把识别错的字写进 text——时间戳和 id 不归你写，"
                "本工具只换文本；确实没有要修的就别调它。"
            )
        by_id = {str(s.get("id", "")): s for s in segs}
        seen: set[str] = set()
        fixed: dict[str, str] = {}
        ledger: list[dict[str, Any]] = []
        for c in corrections:
            sid = str(c.get("id", "")).strip()
            if sid not in by_id:
                raise ValueError(
                    f"修字锚点认不出来：{sid!r} 不在本次转写里。\n"
                    f"真实存在的 id（前 20 个）：{[s.get('id') for s in segs[:20]]}"
                )
            if sid in seen:
                raise ValueError(
                    f"同一个 id 被改了两遍：{sid}——后一条会静默盖掉前一条，请合成一条 text")
            old_text = str(by_id[sid].get("text", ""))
            new_text = re.sub(r"\s+", " ", str(c.get("text", ""))).strip()
            if not new_text:
                raise ValueError(f"{sid} 的 text 是空的：修字不是删段，这句确实不要就别改它")
            old_n, new_n = _unit_count(old_text), _unit_count(new_text)
            tolerance = max(3, (old_n * 3 + 9) // 10)   # 允许 ±30%，且至少 3 个字
            if abs(new_n - old_n) > tolerance:
                raise ValueError(
                    f"{sid} 改动过大（原 {old_n} 个字/词 → 新 {new_n} 个，只允许 ±{tolerance}）。"
                    "这道闸只管同音错别字、专名和漏字，不管换内容——"
                    "想丢掉或换成别的话，请在 speech_rough_cut 的 keep_segments 里选段。"
                )
            seen.add(sid)
            fixed[sid] = new_text
            ledger.append({"id": sid, "clip": by_id[sid].get("clip"),
                           "at": [by_id[sid]["start"], by_id[sid]["end"]],
                           "before": old_text, "after": new_text,
                           "changed_units": new_n - old_n})

        patched: list[dict[str, Any]] = []
        for s in segs:
            seg = dict(s)
            sid = str(seg.get("id", ""))
            if sid in fixed:
                seg["text"] = fixed[sid]      # 只动这一个键，其余逐字保留
                seg["corrected"] = True
            patched.append(seg)
        suspects = []
        for seg in patched:
            why = _suspect(str(seg.get("text", "")))
            if why and not seg.get("corrected"):
                suspects.append({"id": seg.get("id"), "clip": seg.get("clip"),
                                 "at": [seg["start"], seg["end"]],
                                 "text": seg.get("text", ""), "why": why})
        return {"asr_segments": patched, "corrections": ledger,
                "corrected": len(ledger), "unchanged_suspects": suspects,
                "note": "时间戳与 id 未动：字幕、口播粗剪、覆盖层锚点仍按原区间对齐"}


class SpeechRoughCutNode(StoryNode):
    name = "speech_rough_cut"
    display_name = "口播粗剪"
    description = (
        "语音粗剪：依据 ASR 文本保留口播内容段。"
        "推荐做法：先读 asr 结果，由 LLM 分析完整转写文本选出最有价值的段落，"
        "通过 keep_segments 参数传入（start/end/clip）。"
    )
    required_nodes = ["asr"]
    input_schema = _obj("语音粗剪", {
        "target_duration_sec": {
            "type": "number",
            "minimum": 1, "maximum": 600, "unit": "秒",
            "description": "目标成片时长（秒，1~600）；不传则保留全部",
        },
        "highlight": {
            "type": "boolean",
            "description": "true=高光精选模式（需传 keep_segments 指定保留段落）",
        },
        "clip": {
            "type": "string",
            "description": "只从指定 clip（素材编号，如 m2）的 ASR 段中提取；"
                           "不传则对所有素材的 ASR 段统一处理",
        },
        "keep_segments": {
            "type": "array",
            "description": "LLM 选定的段落列表，每项 {start, end, clip, text?}",
            "items": {"type": "object"},
        },
    })

    async def process(self, state, inputs):
        # 修字优先：correct_transcript 不在下面的 required_nodes 里（它是「按需触发」那类
        # 节点，标了 require_explicit_call），所以拦截器没有边可以补它——只能自己探 Store：
        # 用户/模型修过字，这段口播的文本就得按改后的走。
        # 它只换 text、id 与时间戳逐字不动，因此后面的区间合并与选段逻辑一字不用改。
        source = inputs["asr"]
        if await state.store.has("correct_transcript"):
            source = await state.store.get("correct_transcript") or source
        segs = source["asr_segments"]
        clip_filter = inputs.get("clip")
        if clip_filter:
            segs = [s for s in segs if s.get("clip") == clip_filter]
        # 保留有口播覆盖的区间（相邻间隔 < 0.5s 合并：仅消除 ASR 断句毛刺，
        # 不把自然停顿聚成超长段——高光精选需要碎段作为候选，打分层负责偏好整段话题）
        rough: list[dict[str, Any]] = []
        for s in segs:
            if rough and s["clip"] == rough[-1]["clip"] and s["start"] - rough[-1]["end"] < 0.5:
                rough[-1]["end"] = s["end"]
                rough[-1]["text"] += " " + s["text"]
                if s.get("id"):
                    rough[-1]["ids"].append(s["id"])
            else:
                item = dict(s)
                item["ids"] = [s["id"]] if s.get("id") else []
                rough.append(item)

        # LLM 选段优先：Agent 读 ASR 转写后自行挑段落，直接用
        keep = inputs.get("keep_segments")
        if keep:
            resolved: list[dict[str, Any]] = []
            for ks in keep:
                seg = dict(ks)
                if "text" not in seg or not seg.get("text"):
                    for r in rough:
                        if r.get("clip") == seg.get("clip") and abs(
                            float(r["start"]) - float(seg["start"])) < 1.0:
                            seg["text"] = r["text"]
                            break
                # 覆盖层锚点认的是 ASR 段 id；模型手写的 keep_segments 只有秒，
                # 这里按源时间窗把落在其中的 ASR 段 id 补回去，缺了它覆盖层就无处可锚。
                if not seg.get("ids"):
                    seg["ids"] = [
                        r_id for r in rough if r.get("clip") == seg.get("clip")
                        and float(r["end"]) > float(seg["start"])
                        and float(r["start"]) < float(seg["end"])
                        for r_id in r.get("ids", [])]
                resolved.append(seg)
            return {"rough_clips": resolved, "kept_sec": round(sum(
                float(r["end"]) - float(r["start"]) for r in resolved), 2),
                "mode": "llm_selected"}

        # 高光精选：需要 LLM 传 keep_segments，不再用权力词打分替用户决策
        if _wants_highlight(state, inputs) and rough:
            raise ValueError(
                "speech_rough_cut 高光精选模式需要你传入 keep_segments 参数。"
                "请通读 ASR 全文后选出最有价值的段落；用户没指定就按选题自己挑。"
            )
        return {"rough_clips": rough, "kept_sec": round(sum(
            r["end"] - r["start"] for r in rough), 2)}


def _parse_caption_list(raw: str, n: int) -> list[str] | None:
    """把 VL 的批量回答解析成 n 条描述。

    正常形态是 JSON 字符串数组（与帧顺序一一对应）；解析失败或条数不足时，
    把整段文本用作本批每一帧的描述——比降级占位信息量大，也兼容非 JSON 回答。
    """
    try:
        m = re.search(r"\[.*\]", raw, re.S)
        if m:
            arr = json.loads(m.group(0))
            if isinstance(arr, list):
                items = [str(x).strip() for x in arr]
                if len(items) >= n and all(items[:n]):
                    return items[:n]
    except (json.JSONDecodeError, ValueError):
        pass
    text = (raw or "").strip()
    return [text] * n if text else None


_STYLE_TAG_RE = re.compile(r"【风格[：:](.+?)】")


def _extract_style_hints(captions: dict[str, str]) -> str:
    """从各镜 caption 里提取【风格：…】标注，去重合并成一条风格摘要供 LLM 参考。"""
    seen: set[str] = set()
    parts: list[str] = []
    for cap in captions.values():
        for m in _STYLE_TAG_RE.finditer(cap or ""):
            hint = m.group(1).strip()
            if hint and hint not in seen:
                seen.add(hint)
                parts.append(hint)
    return "；".join(parts)


class UnderstandClipsNode(StoryNode):
    name = "understand_clips"
    display_name = "画面理解"
    description = "为每个片段生成内容描述 captions"
    required_nodes = ["split_shots"]

    async def process(self, state, inputs):
        caps = self.settings.caps
        shots = inputs["split_shots"]["clips"]
        warnings: list[str] = []
        # 整轮只解析一次 key（前端配置 → 环境变量 → 回落位）：逐镜再查库等于白加 N 次往返
        vkey, vsrc = await self.providers.resolve_key(state.user_id)

        # 1) 本地抽帧（每镜中点一帧）；并行抽取加速
        frames_dir = self._work(state, "frames")

        async def _extract_one(shot):
            frame = frames_dir / f"{_safe(shot['id'])}.jpg"
            mid = (shot["start"] + shot["end"]) / 2
            try:
                src = await self._local(state, shot["path"], "material")
                await asyncio.to_thread(
                    mediaops.extract_frame, src, mid, frame, caps.proxy_max_side)
                return shot["id"], frame
            except (MediaError, OSError, StorageUnavailable):
                return shot["id"], None

        frame_of = dict(await asyncio.gather(*(_extract_one(s) for s in shots)))

        # 2) 组批发 VL：每批 N 帧一次请求，批数封顶——否则 177 段=177 次带图往返，
        #    600s MCP 超时内跑不完。多批并行发（信号量限并发避免 API 限流）
        batch_n = max(1, int(caps.vl_frames_per_batch))
        max_batches = max(1, int(caps.vl_max_batches))
        batches = [shots[i:i + batch_n] for i in range(0, len(shots), batch_n)]
        if len(batches) > max_batches:
            warnings.append(
                f"镜头数 {len(shots)} 超过批数上限 {max_batches}×{batch_n} 帧，"
                f"后 {len(batches) - max_batches} 批走降级占位")
            batches = batches[:max_batches]

        _vl_prompt = (
            "只输出一个 JSON 字符串数组：第 i 项用一两句中文描述第 i 张画面的"
            "内容、主体与氛围，供短视频文案参考。"
            "如果能看到编辑风格特征（字幕样式/位置、转场效果、色调滤镜、画面节奏），"
            "在描述末尾用【风格：…】标注，"
            "例如「夜景城市航拍，暖色调【风格：快剪约2s一镜，底部白字短句字幕，闪白转场】」。"
            "数组长度必须等于图片数，不要输出解释或代码块标记。")
        # 并发度来自配置（原先硬编码 4）：实测把它提到 8 总耗时近半，
        # 提到 16 快 3.5 倍，而单请求耗时不变——瓶颈在客户端这个数，不在模型侧。
        _vl_sem = asyncio.Semaphore(max(1, int(getattr(caps, "vl_concurrency", 8))))

        async def _vl_batch(batch):
            usable = [(s, frame_of[s["id"]]) for s in batch if frame_of.get(s["id"])]
            if not usable:
                return [], list(s["id"] for s in batch), True
            prompt = f"下面给你 {len(usable)} 张按顺序排列的视频帧。{_vl_prompt}"
            async with _vl_sem:
                try:
                    raw = await asyncio.to_thread(
                        self.providers.vision, [f for _, f in usable], prompt,
                        api_key=vkey, key_source=vsrc)
                    texts = _parse_caption_list(raw, len(usable))
                except (ProviderError, OSError):
                    texts = None
            if texts is None:
                return [], [s["id"] for s, _ in usable], True
            return [(s["id"], t) for (s, _), t in zip(usable, texts)], [], False

        vl_results = await asyncio.gather(*(_vl_batch(b) for b in batches))
        captions: dict[str, str] = {}
        fallback_ids: set[str] = set()
        vl_requests = sum(1 for _, _, failed in vl_results if not failed)
        for pairs, fb_ids, _ in vl_results:
            for sid, t in pairs:
                captions[sid] = t
            fallback_ids.update(fb_ids)

        # 3) 组装：结构字段与逐镜版完全一致，只是 caption 来源变成批量回答
        out: list[dict[str, Any]] = []
        fallback_n = 0
        for shot in shots:
            cap = captions.get(shot["id"])
            if not cap:
                fallback_n += 1
                cap = f"片段{fallback_n}（{shot['duration']:.1f}s，视觉理解降级占位）"
            out.append({"clip": shot["id"], "path": shot["path"],
                        "start": shot["start"], "end": shot["end"],
                        "duration": shot["duration"],
                        "width": shot.get("width", 0), "height": shot.get("height", 0),
                        "fps": shot.get("fps", 0.0),
                        "caption": cap})
        result: dict[str, Any] = {"clip_captions": out, "vl_requests": vl_requests}
        style_hint = _extract_style_hints(captions)
        if style_hint:
            result["style_hint"] = style_hint
        if warnings:
            result["warnings"] = warnings
        return result


class FilterClipsNode(StoryNode):
    name = "filter_clips"
    display_name = "片段筛选"
    description = "按用户要求筛选片段；传 keep_clips（clip ID 列表）直接用 LLM 决策，不传则兜底关键词匹配"
    required_nodes = ["understand_clips"]
    require_explicit_call = True
    input_schema = _obj("片段筛选", {
        "keep_clips": {
            "type": "array", "items": {"type": "string"},
            "description": "LLM 选定的 clip ID 列表（如 [\"m0_s0\",\"m0_s2\"]）；"
                           "传了直接按列表过滤，跳过关键词匹配",
        },
    }, required=["keep_clips"])

    async def process(self, state, inputs):
        caps = inputs["understand_clips"]["clip_captions"]
        keep_clips = inputs.get("keep_clips")
        if not keep_clips:
            raise ValueError(
                "filter_clips 需要你传入 keep_clips 参数（clip ID 列表）。"
                "请先读 understand_clips 的画面描述，按用户要求决定保留哪些片段，"
                "用户没指定就按选题与画面质量自己定。"
            )
        keep_set = set(keep_clips)
        kept = [c for c in caps if c.get("clip") in keep_set]
        return {"clips": kept, "dropped": len(caps) - len(kept),
                "source": "llm_keep_clips"}


class GroupClipsNode(StoryNode):
    name = "group_clips"
    display_name = "片段分组"
    description = "对片段排序分组，组织叙事逻辑；必须传 custom_groups（LLM 决策）"
    required_nodes = ["filter_clips"]
    require_explicit_call = True
    input_schema = _obj("片段分组", {
        "custom_groups": {
            "type": "array",
            "description": "LLM 定义的分组方案，每组含 group_id/clips(clip ID 列表)/summary；"
                           "传了直接用，跳过按素材来源分组",
        },
    }, required=["custom_groups"])

    async def process(self, state, inputs):
        clips = inputs["filter_clips"]["clips"]
        custom = inputs.get("custom_groups")
        if not custom:
            raise ValueError(
                "group_clips 需要你传入 custom_groups 参数（分组方案）。"
                "请按叙事逻辑对片段分组；用户没指定就按「开场抓人→展开→高潮→收尾」自己排。"
            )
        clip_map = {c.get("clip"): c for c in clips}
        groups = []
        for g in custom:
            g_clips = [clip_map[cid] for cid in g.get("clips", []) if cid in clip_map]
            if g_clips:
                groups.append({
                    "group_id": g.get("group_id", f"group_{len(groups)+1:04d}"),
                    "clips": g_clips,
                    "duration": round(sum(c["duration"] for c in g_clips), 3),
                    "summary": g.get("summary", ""),
                })
        if not groups:
            raise ValueError("custom_groups 未能匹配到任何片段，请检查 clip ID 是否正确。")
        return {"groups": groups, "source": "llm_custom_groups"}


# --------------------------------------------------------------------------
# 逻辑与脚本层
# --------------------------------------------------------------------------

class ScriptTemplateRecNode(StoryNode):
    name = "script_template_rec"
    display_name = "脚本模板推荐"
    description = "脚本推荐：基于素材理解结果推荐旁白结构模板；传 template_id 直接用 LLM 决策"
    required_nodes = ["understand_clips"]
    require_explicit_call = True
    input_schema = _obj("脚本模板推荐", {
        "template_id": {
            "type": "string",
            # 枚举源必须是**真实存在**的那几个 id：计划门的参数校验要求每个参数
            # 「值能反查」（枚举 / 开关 / 带界数值 / 曲库标签），只给描述不给 enum
            # 会被判「没有可反查的枚举源」而打回——真机实测两次出卡都卡在这里：
            # 模型填的 tpl_vlog_3act 本身是对的，但服务端无从核验，只能拒绝。
            # 模板是固定集合（data/templates.json），直接列进 schema 即可。
            "enum": _template_ids(),
            "description": "LLM 选定的模板 ID，取值见 enum；传了直接用，跳过关键词匹配",
        },
    }, required=["template_id"])

    async def process(self, state, inputs):
        templates = load_templates()
        custom_tpl = inputs.get("template_id")
        if not custom_tpl:
            raise ValueError(
                "script_template_rec 需要你传入 template_id 参数。"
                "请根据内容选择合适的脚本结构模板；用户没指定就按选题自己选。"
            )
        tpl = next((t for t in templates if t["id"] == custom_tpl), None)
        if not tpl:
            raise ValueError(f"template_id- {custom_tpl} 不存在，可选：{[t['id'] for t in templates]}")
        return {"templates": [tpl], "source": "llm_template_id"}


# 文案生成的提示词在 `prompts/script_prompt.md`（2026-10-14 从本文件搬出，与
# agent_framework 侧同一套口径：提示词都在 prompts/，代码里不留第二份）。
# 它带 `{style}/{request}/{structure}/{groups}` 四个命名占位，调用点照旧 `.format(...)`；
# 文件里的 JSON 示例用 `{{`/`}}` 转义，与内联时保持一致。
_SCRIPT_PROMPT = read_prompts_file("script_prompt.md")


def normalize_custom_script(raw_custom: Any) -> str:
    """把模型给的 ``custom_script`` 归一成「每行一句」的干净文本。

    四种输入都要认（模型实际给过这四种）：
      · ``None`` / 空           → 空串（调用方据空串回落到 LLM 生成）
      · 字符串                  → 原样（按空行分段的手写文本）
      · 字符串数组              → 换行拼接
      · **对象数组**            → 取每项的 text/raw_text/sentence

    最后一种曾经出过真机事故：模型传
    ``[{"group": "group_0001", "text": "小白兔…"}]``，而当时用 ``str(x)`` 硬转，
    于是每项变成 Python 字面量串 ``"{'group': 'group_0001', 'text': '小白兔…'}"``
    （单引号 + 花括号），脏字符一路进字幕，用户看到一屏 ``{'group': ...}``，
    渲染反复失败、模型报「文案生成节点坏了」。

    另外做一层兜底：整串文本里若仍残留这种字面量，把 ``text`` 的值抠出来
    （模型也可能把它当**一个字符串**传进来）。

    做成模块级函数而不是写在 ``process`` 里：这样用例可以直接 import 它。
    埋在方法里就只能靠 exec 抠源码来测——那正是「测试与生产各写一份」的来源。
    """
    raw = raw_custom
    if isinstance(raw, Mapping):
        return ""          # 已是最终结构对象，由调用方另走一条路
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for x in raw:
            if isinstance(x, Mapping):
                txt = x.get("text") or x.get("raw_text") or x.get("sentence") or ""
                if isinstance(txt, (list, tuple)):
                    txt = " ".join(str(v) for v in txt)
                txt = str(txt).strip()
                if txt:
                    parts.append(txt)
            else:
                s = str(x).strip()
                if s:
                    parts.append(s)
        text = "\n".join(parts).strip()
    else:
        text = str(raw or "").strip()

    # 兜底：清掉残留的 Python 字面量外壳
    if text and "{" in text and "'" in text and ("'text'" in text or "'group'" in text):
        salvaged: list[str] = []
        for line in text.splitlines():
            found = re.findall(r"['\"]text['\"]\s*:\s*['\"]([^'\"]+)['\"]", line)
            if found:
                salvaged.extend(found)
            elif line.strip() and not line.strip().startswith("{"):
                salvaged.append(line.strip())
        if salvaged:
            text = "\n".join(salvaged).strip()
    return text


class GenerateScriptNode(StoryNode):
    name = "generate_script"
    display_name = "文案生成"
    description = "根据分组与推荐脚本模板生成视频文案 group_scripts"
    required_nodes = ["group_clips", "script_template_rec"]
    input_schema = _obj("文案生成", {"custom_script": {
        "anyOf": [{"type": "string"},
                  {"type": "array", "items": {"type": "string"}},
                  {"type": "object", "additionalProperties": True}],
        "description": "用户指定的成品文案：字符串=按空行分段的手写文本；"
                       "字符串数组=每段一句（会按换行合并后再分段）；"
                       "对象=最终结构 {title, group_scripts:[{group_id, raw_text}]}。不传则由 LLM 生成"}})

    async def process(self, state, inputs):
        groups = inputs["group_clips"]["groups"]
        tpl = inputs["script_template_rec"]["templates"][0]
        raw_custom = inputs.get("custom_script")
        custom_obj: dict[str, Any] | None = None   # LLM 常直接给最终结构对象：{"title", "group_scripts":[…]}
        if isinstance(raw_custom, dict):
            custom_obj = raw_custom
            custom = ""
        else:
            # 归一逻辑抽成模块级 normalize_custom_script（见它的 docstring）：
            # 这样用例能直接 import 测，不必用 exec 抠源码。
            custom = normalize_custom_script(raw_custom)
        parsed: dict[str, Any] | None = None
        if custom_obj is not None:
            parsed = custom_obj
        elif not custom:
            brief = "\n".join(
                f"- {g['group_id']}: {g['summary']}" for g in groups)
            prompt = _SCRIPT_PROMPT.format(
                style=tpl["style"], request=state.user_request or "自由发挥",
                structure=json.dumps(tpl["structure"], ensure_ascii=False),
                groups=brief)
            try:
                raw = await self._capped(self.providers.llm([
                    {"role": "system", "content": "你只输出合法 JSON。"},
                    {"role": "user", "content": prompt}]))
                m = re.search(r"\{.*\}", raw, re.S)
                parsed = json.loads(m.group(0)) if m else None
            except (ProviderError, TimeoutError, json.JSONDecodeError):
                parsed = None
        sentences_map = {
            "tpl_knowledge_talk": 3, "tpl_product_review": 3, "tpl_vlog_3act": 4, "tpl_free": 2,
        }
        scripts = []
        custom_entries = (custom_obj or {}).get("group_scripts") or []
        for i, g in enumerate(groups):
            text = ""
            if custom_entries and i < len(custom_entries):
                entry = custom_entries[i]
                text = (str(entry.get("raw_text") or entry.get("text") or "").strip()
                        if isinstance(entry, dict) else str(entry).strip())
            elif custom:
                parts = [p.strip() for p in re.split(r"\n{2,}|==+", custom) if p.strip()]
                text = parts[i] if i < len(parts) else (parts[-1] if parts else g["summary"])
            elif parsed and i < len(parsed.get("groups", [])):
                text = str(parsed["groups"][i].get("raw_text", "")).strip()
            if not text:
                text = g["summary"].replace("；", "。") + "。这就是这段视频的看点。"
                src = "fallback"
            else:
                src = "custom" if (custom or custom_entries) else "llm"
            sentences = [s.strip() for s in re.split(r"[。！？!?\n]", text) if s.strip()]
            scripts.append({
                "group_id": g["group_id"], "raw_text": text,
                "sentences": sentences, "template": tpl["id"], "source": src,
            })
        title = (parsed or {}).get("title") or (state.user_request[:12] or "未命名")
        return {"group_scripts": scripts, "title": title}


_KEEP_ORIGINAL_AUDIO_PROP = {
    "keep_original_audio": {
        "type": "boolean",
        "description": "true=保留口播原声做混剪（配音环节跳过，字幕用 ASR 原文，空镜画面铺在原声下）",
    },
}

# 时间线规划 + 渲染的公共入参：原声开关 + 高光精选参数
_TIMELINE_PROPS = {
    **_KEEP_ORIGINAL_AUDIO_PROP,
    "target_duration_sec": {
        "type": "number",
        "minimum": 1, "maximum": 600, "unit": "秒",
        "description": "目标成片时长（秒，1~600）；高光精选模式下截到此长度，避免长演讲爆渲染",
    },
    "highlight": {
        "type": "boolean",
        "description": "true=高光精选模式（需 LLM 传 keep_segments 指定保留段落）",
    },
    "speaker_ratio": {
        "type": "number", "minimum": 0, "maximum": 1,
        "description": "原声混剪模式下口播源出镜画面占比（0~1）；如 0.2=出镜20%+空镜80%；"
                       "不传默认 0.2；仅 keep_original_audio=true 时生效",
    },
}


def _wants_original_audio(state, inputs) -> bool:
    flag = inputs.get("keep_original_audio")
    if flag is None:
        flag = state.flags.get("keep_original_audio") if getattr(state, "flags", None) else None
    return bool(flag) if flag is not None else False


def _wants_highlight(state, inputs) -> bool:
    flag = inputs.get("highlight")
    if flag is None:
        flag = state.flags.get("highlight") if getattr(state, "flags", None) else None
    return bool(flag) if flag is not None else False


def _resolve_target_duration(state, inputs, default: float | None) -> float | None:
    """目标时长优先级：显式入参 > state.flags > 默认值。"""
    val = inputs.get("target_duration_sec")
    if val is None:
        val = state.flags.get("target_duration_sec") if getattr(state, "flags", None) else None
    if val is not None:
        return max(3.0, float(val))
    return default


def _resolve_speaker_ratio(inputs) -> float:
    """出镜占比优先级：显式入参 > 默认 0.2。"""
    val = inputs.get("speaker_ratio")
    if val is not None:
        return max(0.0, min(1.0, float(val)))
    return 0.2



async def _original_timeline_or_none(node, state, inputs):
    """原声保真混剪：口播段串联为音轨，空镜画面铺底，字幕取 ASR 原文；不满足条件回 None。"""
    if not _wants_original_audio(state, inputs):
        return None
    groups = inputs["group_clips"]["groups"]
    bgm = inputs["select_BGM"]["bgm"]
    rough = (inputs.get("speech_rough_cut") or {}).get("rough_clips") or []
    if not rough:
        # 素材没有可转写的口播，但用户明确要了原声：换成配音就是违背承诺，
        # 音轨就取每段画面自己的声音。
        return _build_original_from_clips(groups, bgm, node.settings.caps.bgm_volume)
    # 安全网：即使 rough_cut 未精选，也按 target_duration_sec 截断避免爆渲染
    target = _resolve_target_duration(state, inputs, None)
    if target:
        total = sum(float(r["end"]) - float(r["start"]) for r in rough)
        if total > target * 1.2:
            truncated: list[dict[str, Any]] = []
            acc = 0.0
            for r in rough:
                dur = float(r["end"]) - float(r["start"])
                if acc + dur > target * 1.1:
                    break
                truncated.append(r)
                acc += dur
            if truncated:
                rough = truncated
    loaded = inputs.get("load_media") or await state.store.get("load_media") or {}
    media_list = loaded.get("media") or []
    media_by_id = {m.get("id"): m for m in media_list}
    return _build_original_timeline(groups, rough, media_by_id, bgm,
                                    node.settings.caps.bgm_volume,
                                    speaker_ratio=_resolve_speaker_ratio(inputs))


def _build_original_timeline(clips_groups, rough, media_by_id, bgm_path, bgm_volume,
                             *, speaker_ratio=0.2):
    """时间线总长由口播原声驱动；画面按 speaker_ratio 混合出镜与空镜。"""
    audio_events: list[dict[str, Any]] = []
    subtitles: list[dict[str, Any]] = []
    audio_paths: set[str] = set()
    t = 0.0
    for r in rough:
        m = media_by_id.get(r["clip"])
        if m is None:
            continue
        dur = max(0.2, float(r["end"]) - float(r["start"]))
        audio_events.append({"path": m["path"], "start": round(t, 3), "end": round(t + dur, 3),
                             "src_start": r["start"], "src_end": r["end"], "kind": "original"})
        subtitles.append({"text": r.get("text", ""), "start": round(t, 3),
                          "end": round(t + dur - 0.05, 3), "style": "subtitle_clean"})
        t += dur
        audio_paths.add(m["path"])
    total = round(t, 3)
    if total <= 0:
        return None
    # 画面轨：按 speaker_ratio 混合出镜与空镜
    broll = [c for g in clips_groups for c in g["clips"] if c["path"] not in audio_paths]
    if not broll:
        broll = [c for g in clips_groups for c in g["clips"]]
    speaker_clips: list[dict[str, Any]] = []
    for r in rough:
        m = media_by_id.get(r["clip"])
        if m is None:
            continue
        speaker_clips.append({
            "path": m["path"],
            "duration": max(0.2, float(r["end"]) - float(r["start"])),
            "start": float(r["start"]),
        })
    events: list[dict[str, Any]] = []
    # 口播段在**墙壁时间**上的映射：(墙起, 墙止, 源起, 源止, 素材路径)。
    #
    # 为什么必须有它：出镜画面取哪个源时刻，**不能**由「第几个出镜片段」决定，
    # 只能由「这个墙壁时刻声音正在播源片的哪一秒」决定。
    # 真机事故（用户原话「回到邓紫棋的画面的时候音画不同步啊」）：
    # 原实现 `c = speaker_clips[si % len(...)]` 后直接用它自己的 `start` 当 src_start，
    # 而出镜段的序号 si 只在用到出镜时才自增，与口播段落序号根本不同步，
    # 于是画面源时刻一路漂——实测同一墙壁窗 16.84~40.36 上，
    # 声音播原片 201.99~225.51、画面却取 197.92~221.44，**错了 4.07 秒**（口型对不上）。
    speech_spans: list[tuple[float, float, float, float, str]] = []
    _w = 0.0
    for r in rough:
        m = media_by_id.get(r["clip"])
        if m is None:
            continue
        _dur = max(0.2, float(r["end"]) - float(r["start"]))
        speech_spans.append((_w, _w + _dur, float(r["start"]), float(r["end"]),
                             m["path"]))
        _w += _dur

    def _speech_at(wall: float) -> tuple[float, float, str] | None:
        """墙壁时刻 → （该刻正在播的源时刻, 本口播段的墙止, 素材路径）。"""
        for w0, w1, s0, _s1, path in speech_spans:
            if w0 <= wall < w1:
                return s0 + (wall - w0), w1, path
        return None

    t = 0.0
    bi = 0
    speaker_dur = 0.0
    while t < total - 0.05 and (broll or speaker_clips):
        use_speaker = bool(speaker_clips) and speaker_dur < speaker_ratio * (t + 0.5)
        hit = _speech_at(t) if use_speaker else None
        if hit is None:
            use_speaker = False
        if use_speaker:
            # 出镜段：画面取自**与声音同一个源时刻**，并只播到本口播段结束
            # （跨段就会把下一句的画面提前放出来，口型又对不上）。
            src_s, span_end, src_path = hit
            seg_end = min(total, span_end)
            events.append({"path": src_path, "start": round(t, 3),
                           "end": round(seg_end, 3),
                           "src_start": round(src_s, 3),
                           "src_end": round(src_s + max(0.0, seg_end - t), 3)})
            speaker_dur += seg_end - t
            t = seg_end
            continue
        if broll:
            c = broll[bi % len(broll)]
            bi += 1
        else:
            break
        seg_end = min(total, t + max(0.5, float(c["duration"])))
        src_s = float(c.get("start", 0.0))
        events.append({"path": c["path"], "start": round(t, 3), "end": round(seg_end, 3),
                       "src_start": round(src_s, 3), "src_end": round(src_s + seg_end - t, 3)})
        t = seg_end
    ref = broll[0] if broll else (speaker_clips[0] if speaker_clips else {})
    return {
        "width": ref.get("width") or 1280, "height": ref.get("height") or 720,
        "fps": ref.get("fps") or 25.0, "duration": total,
        "events": events, "audio_events": audio_events, "subtitles": subtitles,
        "bgm": {"path": bgm_path, "volume": bgm_volume} if bgm_path else None,
        "transition_styles": [], "mode": "original_audio",
    }


def _build_original_from_clips(clips_groups, bgm_path, bgm_volume):
    """没有口播段但显式要原声：音轨取每段画面自己的声音窗口，画面与音频同段对齐。

    字幕留空——没有 ASR 原文就没有「原声」的字幕，拿画面描述凑一条是假动作。
    """
    events: list[dict[str, Any]] = []
    audio_events: list[dict[str, Any]] = []
    t = 0.0
    ref: dict[str, Any] = {}
    for g in clips_groups:
        for c in g["clips"]:
            dur = max(0.2, float(c["duration"]))
            src_start = round(float(c.get("start", 0.0)), 3)
            src_end = round(src_start + dur, 3)
            if not ref:
                ref = c
            events.append({"path": c["path"], "start": round(t, 3), "end": round(t + dur, 3),
                           "src_start": src_start, "src_end": src_end})
            audio_events.append({"path": c["path"], "start": round(t, 3), "end": round(t + dur, 3),
                                 "src_start": src_start, "src_end": src_end, "kind": "original"})
            t += dur
    total = round(t, 3)
    if total <= 0:
        return None
    return {
        "width": ref.get("width") or 1280, "height": ref.get("height") or 720,
        "fps": ref.get("fps") or 25.0, "duration": total,
        "events": events, "audio_events": audio_events, "subtitles": [],
        "bgm": {"path": bgm_path, "volume": bgm_volume} if bgm_path else None,
        "transition_styles": [], "mode": "original_audio",
    }


class GenerateVoiceoverNode(StoryNode):
    name = "generate_voiceover"
    display_name = "口播配音"
    description = "根据文案生成配音（原声混剪模式下自动跳过）"
    required_nodes = ["generate_script"]
    input_schema = _obj("配音生成", _KEEP_ORIGINAL_AUDIO_PROP)

    async def process(self, state, inputs):
        # 原声模式：音轨由素材原声承担，不合成 TTS（有无口播段都一样）
        if _wants_original_audio(state, inputs):
            return {"voiceover": [], "mode": "original_audio"}
        # 逐组并发（不是逐组串着等）：每组一次网络往返、纯粹是等待，10 组串起来就是
        # 10 个 provider_timeout 的窗口。并发度有上限（caps.tts_concurrency）——
        # 免费 TTS 有软限流，打太狠会被拒，而这条链的降级是「静音垫」，
        # 那是质量退化而不是变慢。
        sem = asyncio.Semaphore(max(1, int(getattr(
            self.settings.caps, "tts_concurrency", 4))))

        async def _one(s: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                dst = self._work(state, "voiceover") / f"{_safe(s['group_id'])}.mp3"
                try:
                    await self._capped(self.providers.tts(s["raw_text"], dst))
                    src = "edge-tts"
                except (ProviderError, TimeoutError):
                    dst = self._work(state, "voiceover") / f"{_safe(s['group_id'])}-fb.wav"
                    await asyncio.to_thread(mediaops.silent_wav, dst,
                                            max(2.0, len(s["raw_text"]) * 0.22))
                    src = "silent_fallback"
                try:
                    info = await asyncio.to_thread(mediaops.probe, dst)
                    dur = float(info["duration"])
                except MediaError:
                    dur = max(2.0, len(s["raw_text"]) * 0.22)
                # 自产的字节只有进了对象存储才谈得上「产物」：工作区随时会被回收
                ref = await self._keep(state, dst, "voiceover")
                return {"group_id": s["group_id"], "path": ref,
                        "duration": round(dur, 3), "source": src}

        # gather 保序：voiceover 与 group_scripts 的下标必须一一对应
        # （下游 plan_timeline 按 group_id 取时长，错位就是音画不同步）。
        out = list(await asyncio.gather(
            *[_one(s) for s in inputs["generate_script"]["group_scripts"]]))
        return {"voiceover": out}


class GenerateAITransitionNode(StoryNode):
    name = "generate_ai_transition"
    display_name = "AI转场生成"
    description = ("AI 转场生成：在相邻分组之间生成转场效果片段。可传 styles 逐接缝指定样式"
                   "（按氛围选；不传则在各接缝间轮换，不再全片同一种）")
    required_nodes = ["group_clips"]
    input_schema = _obj("AI 转场", {
        "styles": {
            "type": "array", "items": {"type": "string", "enum": list(TRANSITION_STYLES)},
            "description": "逐接缝的转场样式（第 i 项给第 i 处接缝；比接缝少时循环使用）",
        },
    })

    async def process(self, state, inputs):
        caps = self.settings.caps
        groups = inputs["group_clips"]["groups"]
        picked = [str(x) for x in (inputs.get("styles") or []) if str(x) in TRANSITION_STYLES]
        # 没指定时从随机起点开始逐接缝轮换：原先 random.choice 一次给全片同一种转场。
        start = random.randrange(len(TRANSITION_STYLES))

        def style_at(i: int) -> str:
            if picked:
                return picked[i % len(picked)]
            return TRANSITION_STYLES[(start + i) % len(TRANSITION_STYLES)]
        # 逐对并发：每条转场是一次 ffmpeg xfade（走 to_thread，真进程级并行，
        # 抢的是 CPU），相邻对之间没有任何数据依赖。此前是 for 循环逐条 await，
        # N 个分组就白等 N 次编解码。
        # 并发度必须封顶（caps.transition_concurrency）：这台机器同时还要跑
        # 逐镜渲染与 ASR，ffmpeg 抢过头是整条链一起变慢，不是这一节点变快。
        sem = asyncio.Semaphore(max(1, int(getattr(
            caps, "transition_concurrency", 3))))

        async def _one(i: int, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any] | None:
            if not (a.get("clips") and b.get("clips")):
                return None
            style = style_at(i)
            tail, head = a["clips"][-1], b["clips"][0]
            dst = self._work(state, "ai_transitions") / \
                f"{_safe(a['group_id'])}_{_safe(b['group_id'])}.mp4"
            try:
                tail_src = await self._local(state, tail["path"], "material")
                head_src = await self._local(state, head["path"], "material")
                async with sem:
                    await asyncio.to_thread(
                        mediaops.xfade_clip, tail_src, head_src,
                        max(tail["start"], tail["end"] - caps.transition_sec),
                        head["start"], dst, style, caps.transition_sec,
                        (head["width"] or 1280, head["height"] or 720))
                return {"path": await self._keep(state, dst, "ai_transitions"),
                        "style": style,
                        "between": [a["group_id"], b["group_id"]],
                        "duration": caps.transition_sec}
            except Exception as exc:  # noqa: BLE001 - 转场缺失不阻断主链路
                logger.warning(
                    "AI 转场片段生成失败 %s → %s（%s: %s）",
                    a.get("group_id"), b.get("group_id"),
                    type(exc).__name__, exc,
                )
                return None

        pairs = list(zip(groups, groups[1:]))
        done = await asyncio.gather(*[_one(i, a, b) for i, (a, b) in enumerate(pairs)])
        # 顺序照 pairs 保下来（缺的跳过）：下游按 between 找对应分组，
        # 顺序错乱会让「第几段用哪个转场」与编排对不上。
        transitions = [t for t in done if t is not None]
        return {"ai_transitions": transitions}


class TransitionRecNode(StoryNode):
    name = "transition_rec"
    display_name = "转场推荐"
    description = "转场推荐；必须传 custom_transitions（LLM 决策）"
    required_nodes = ["generate_script"]
    require_explicit_call = True
    input_schema = _obj("转场推荐", {
        "custom_transitions": {
            "type": "array",
            "description": "LLM 选定的转场样式列表，每项含 group_id/style；传了直接用",
        },
    }, required=["custom_transitions"])

    async def process(self, state, inputs):
        scripts = inputs["generate_script"]["group_scripts"]
        custom = inputs.get("custom_transitions")
        if not custom:
            raise ValueError(
                "transition_rec 需要你传入 custom_transitions 参数。"
                "请根据每组内容氛围自己选择转场样式（用户没指定就由你定）。"
            )
        return {"transitions": custom, "source": "llm_custom_transitions"}


class TextRecNode(StoryNode):
    name = "text_rec"
    display_name = "花字推荐"
    description = "文本推荐；必须传 custom_styles（LLM 决策）"
    required_nodes = ["generate_script"]
    require_explicit_call = True
    input_schema = _obj("花字推荐", {
        "custom_styles": {
            "type": "array",
            "description": "LLM 选定的字幕样式列表，每项含 group_id/style；传了直接用",
        },
    }, required=["custom_styles"])

    async def process(self, state, inputs):
        scripts = inputs["generate_script"]["group_scripts"]
        custom = inputs.get("custom_styles")
        if not custom:
            raise ValueError(
                "text_rec 需要你传入 custom_styles 参数。"
                "请根据每组内容选择字幕样式；用户没指定就由你定。"
            )
        return {"text_effects": custom, "source": "llm_custom_styles"}


class SelectBGMNode(StoryNode):
    name = "select_BGM"
    display_name = "背景音乐选择"
    description = "选择合适的背景音乐（可显式传 query 指定歌名，如 query='邓紫棋 Someday I'll Fly'）"
    required_nodes = ["generate_script"]
    input_schema = _obj("选配乐", {"query": {"type": "string", "description": "歌曲名/关键词，优先于 user_request"}})

    async def process(self, state, inputs):
        conv = state.conversation_id or None
        # 显式 query 优先于整段 user_request——LLM 传歌名不再被整句话稀释
        req = str(inputs.get("query") or "").strip() or (state.user_request or "")
        pool = await self.storage.materials.search(
            state.user_id, req, conv_id=conv, kinds=("audio",), origin="bgm", limit=5)
        if not pool:      # 没建曲库：用户上传的音频里挑一条最贴题的当 BGM
            pool = await self.storage.materials.search(
                state.user_id, req, conv_id=conv, kinds=("audio",), limit=5)
        if pool:
            row = pool[0]
            # 素材本来就在对象存储里：这里没必要先下载一份本机副本给渲染层再传回去
            return {"bgm": to_ref(row["object_key"]), "material_id": row["id"],
                    "source": "materials", "filename": row["filename"]}
        # 无曲库：生成轻量占位音轨而非失败（渲染层音量已压低）
        dst = self._work(state, "bgm") / "placeholder_bgm.wav"
        await asyncio.to_thread(mediaops.tone_wav, dst, 12.0, 196)
        return {"bgm": await self._keep(state, dst, "bgm"),
                "source": "generated_placeholder"}


# --------------------------------------------------------------------------
# 时间轴规划层
# --------------------------------------------------------------------------

def _speech_paths_from_inputs(inputs) -> set[str]:
    """从 speech_rough_cut + load_media 提取有 ASR 内容的素材路径（用于画面轨排除）。"""
    rough = (inputs.get("speech_rough_cut") or {}).get("rough_clips") or []
    if not rough:
        return set()
    loaded = inputs.get("load_media") or {}
    media_by_id = {m.get("id"): m for m in (loaded.get("media") or [])}
    return {m["path"] for r in rough
            if (m := media_by_id.get(r["clip"])) is not None}


def _build_timeline(clips_groups, scripts, voiceover, bgm_path, bgm_volume,
                    *, transitions=None, text_effects=None, transition_files=None,
                    exclude_paths=None):
    """把分组片段/文案/配音/BGM 排成多轨时间线（render 侧唯一依赖的结构）。

    exclude_paths：口播源素材路径集合——画面轨中这些片段用空镜替换，
    保持组结构与配音/字幕对齐不变（TTS 模式下也不露演讲人脸）。
    """
    vo_by_group = {v["group_id"]: v for v in voiceover}
    sc_by_group = {s["group_id"]: s for s in scripts}
    tr_style = {t["group_id"]: t["style"] for t in (transitions or [])}
    tx_style = {t["group_id"]: t["style"] for t in (text_effects or [])}
    exclude_set = set(exclude_paths or [])
    # 空镜池：用于替换画面轨中的口播源片段
    pool = [c for g in clips_groups for c in g["clips"] if c["path"] not in exclude_set]
    pool_i = 0

    events: list[dict[str, Any]] = []
    subtitles: list[dict[str, Any]] = []
    audio_events: list[dict[str, Any]] = []
    t = 0.0
    ref = next((c for g in clips_groups for c in g["clips"]
                if not exclude_set or c["path"] not in exclude_set), None) \
        or next((c for g in clips_groups for c in g["clips"]), None)
    for gi, g in enumerate(clips_groups):
        g_start = t
        for c in g["clips"]:
            # 画面轨：口播源片段用空镜替换，保持时长与组结构不变
            vis = c
            if exclude_set and c["path"] in exclude_set and pool:
                vis = pool[pool_i % len(pool)]
                pool_i += 1
            vis_dur = min(c["duration"], vis["duration"])
            events.append({"path": vis["path"], "start": round(t, 3),
                           "end": round(t + c["duration"], 3),
                           "src_start": vis["start"],
                           "src_end": round(vis["start"] + vis_dur, 3)})
            t += c["duration"]
        vo = vo_by_group.get(g["group_id"])
        sc = sc_by_group.get(g["group_id"])
        if vo:
            # 音轨事件必须自带 duration：渲染侧（ffmpeg 兜底路径）按
            # src_end → end → src_start+duration 推这一段该取多长，缺了就退成 0、
            # 抽出一段静音（整条兜底路径出无声片）。写清楚，别让下游去猜。
            audio_events.append({"path": vo["path"], "start": round(g_start, 3),
                                 "duration": float(vo.get("duration") or 0.0),
                                 "group_id": g["group_id"]})
            # 字幕：按句子均摊到该组（视频与配音取较长者）
            span = max(t - g_start, vo["duration"])
            sents = (sc or {}).get("sentences") or []
            if sents:
                per = span / len(sents)
                for si, sent in enumerate(sents):
                    subtitles.append({"text": sent,
                                      "start": round(g_start + si * per, 3),
                                      "end": round(g_start + (si + 1) * per - 0.05, 3),
                                      "style": tx_style.get(g["group_id"], "subtitle_clean")})
            t = max(t, g_start + vo["duration"])
            # 配音比画面长时，必须把画面**铺满**到配音结束为止。
            # 原先只把时间指针 t 推到配音末尾、不给画面补事件，于是画面轨比音轨短：
            # 成片尾段画面定格在最后一帧、音轨被 -shortest 截断（实测 6.0s 配音配
            # 1.5s 画面 → 成片 format 6.0s，但音轨只有 1.499s）。
            # 真实场景几乎必触发：60~120 字旁白 ≈15-30s，而 LLM 常只分到两三个短镜头。
            # 用空镜池继续铺（池取自本组之外的同批素材；没有池就循环本组画面），
            # 保持既有事件形状（path/src_start/src_end），渲染侧无需改。
            gap = round(t - g_start - sum(c["duration"] for c in g["clips"]), 3)
            fillers = [c for c in pool if c["path"] not in exclude_set] or \
                      [c for c in g["clips"]]
            # 从素材**可用的源区间**里循环取（不能顺着往后读：源片只有 3s 时，
            # 读到 3s 之后 ffmpeg 会切出空片段，整条画面轨就塌了）。
            pool_cursor = 0.0
            guard = 0
            while gap > 0.04 and fillers and guard < 256:
                guard += 1
                f = fillers[(gi + guard) % len(fillers)]
                avail = max(0.04, float(f["duration"]))
                take = min(avail, gap)
                # 在本素材内部循环：从 pool_cursor 起取 take，越界就回到起点重算。
                src_off = pool_cursor
                if src_off + take > avail:
                    src_off = 0.0
                src_start = float(f.get("start", 0.0)) + src_off
                events.append({"path": f["path"], "start": round(t - gap, 3),
                               "end": round(t - gap + take, 3),
                               "src_start": round(src_start, 3),
                               "src_end": round(src_start + take, 3),
                               "kind": "vo_fill"})
                pool_cursor = src_off + take
                if pool_cursor >= avail - 0.001:
                    pool_cursor = 0.0
                gap = round(gap - take, 3)
        # AI 转场片段插在组间
        if transition_files and gi < len(transition_files):
            tf = transition_files[gi]
            events.append({"path": tf["path"], "start": round(t, 3),
                           "end": round(t + tf["duration"], 3),
                           "src_start": 0.0, "src_end": tf["duration"],
                           "kind": "transition"})
            t += tf["duration"]
    return {
        "width": (ref or {}).get("width") or 1280,
        "height": (ref or {}).get("height") or 720,
        "fps": (ref or {}).get("fps") or 25.0,
        "duration": round(t, 3),
        "events": events,
        "audio_events": audio_events,
        "subtitles": subtitles,
        "bgm": {"path": bgm_path, "volume": bgm_volume} if bgm_path else None,
        "transition_styles": [tr_style.get(g["group_id"]) for g in clips_groups],
    }


def _trim_timeline(tl: dict[str, Any], target: float | None
                   ) -> tuple[dict[str, Any], str | None]:
    """把时间线硬裁到目标秒数：计划卡承诺的秒数要落在画面上，不是只落在选段偏好里。

    必须裁事件本体而不是只改 duration——ffmpeg 兜底路径不看 duration，成片长度就是各
    事件 src 窗口之和（``_render_via_ffmpeg``）。没给目标或本就不超则原样返回、说明为 None。
    """
    if not target or float(tl.get("duration") or 0) <= target:
        return tl, None
    limit = float(target)

    def _clip(item: dict[str, Any]) -> dict[str, Any] | None:
        start = float(item["start"])
        if start >= limit - 0.02:
            return None
        out = dict(item)
        if "end" in item:
            end = min(float(item["end"]), limit)
            out["end"] = round(end, 3)
        else:
            end = limit
        if item.get("src_start") is not None and item.get("src_end") is not None:
            src_start = float(item["src_start"])
            out["src_end"] = round(min(float(item["src_end"]),
                                       src_start + max(0.05, end - start)), 3)
        return out

    events = [e for e in (_clip(x) for x in tl.get("events", [])) if e]
    audio = [a for a in (_clip(x) for x in tl.get("audio_events", [])) if a]
    overlays = [o for o in (_clip(x) for x in tl.get("overlay_events", [])
                            if isinstance(x, dict) and x.get("start") is not None)
                if o and o["end"] > o["start"]]
    subs = [s for s in (_clip(x) for x in tl.get("subtitles", []))
            if s and s["end"] > s["start"]]
    total = round(max([float(e["end"]) for e in events]) if events else limit, 3)
    note = f"已按目标时长裁到 {total}s（原 {tl.get('duration')}s）"
    trimmed = {**tl, "duration": total, "events": events,
               "audio_events": audio, "subtitles": subs}
    if overlays:
        trimmed["overlay_events"] = overlays
    else:
        trimmed.pop("overlay_events", None)
    return trimmed, note


def _plan_output(state, inputs, tl: dict[str, Any], key: str) -> dict[str, Any]:
    """三个 plan 节点共同的收尾：目标时长落地 + 裁过就在输出里说明。"""
    tl, note = _trim_timeline(tl, _resolve_target_duration(state, inputs, None))
    out = {key: tl}
    if note:
        out["notes"] = [note]
    return out


class PlanTimelineNode(StoryNode):
    name = "plan_timeline"
    display_name = "时间线编排"
    description = "基础时间线规划：把片段/文案/配音/BGM 组织成时间线（固定步骤；支持 keep_original_audio 原声混剪）"
    required_nodes = ["speech_rough_cut", "group_clips", "generate_script",
                      "generate_voiceover", "select_BGM"]
    # 调用方直接传 `timeline` = 这一步的产物已经有了 → 拦截器跳过本节点（R16）。
    # 与工具描述里「可直接传 timeline 跳过规划工具」那句话对齐；以前描述这么说、
    # 实现照样补跑 plan_timeline，属于描述与实现不符。
    output_keys = ("timeline",)
    input_schema = _obj("时间线规划", _TIMELINE_PROPS)

    async def process(self, state, inputs):
        tl = await _original_timeline_or_none(self, state, inputs)
        if tl is None:
            tl = _build_timeline(
                inputs["group_clips"]["groups"],
                inputs["generate_script"]["group_scripts"],
                inputs["generate_voiceover"]["voiceover"],
                inputs["select_BGM"]["bgm"], self.settings.caps.bgm_volume,
                exclude_paths=_speech_paths_from_inputs(inputs))
        return _plan_output(state, inputs, tl, "timeline")


class PlanTimelineProNode(StoryNode):
    name = "plan_timeline_pro"
    display_name = "时间线编排·专业版"
    description = "规划时间轴-专业版：在基础时间线上并入推荐的转场与花字/字幕样式（同样支持原声混剪）"
    required_nodes = ["speech_rough_cut", "group_clips", "generate_script",
                      "generate_voiceover", "select_BGM", "transition_rec", "text_rec"]
    output_keys = ("timeline", "timeline_pro")
    input_schema = _obj("时间线规划（专业版）", _TIMELINE_PROPS)

    async def process(self, state, inputs):
        tl = await _original_timeline_or_none(self, state, inputs)
        if tl is None:
            tl = _build_timeline(
                inputs["group_clips"]["groups"],
                inputs["generate_script"]["group_scripts"],
                inputs["generate_voiceover"]["voiceover"],
                inputs["select_BGM"]["bgm"], self.settings.caps.bgm_volume,
                transitions=inputs["transition_rec"]["transitions"],
                text_effects=inputs["text_rec"]["text_effects"],
                exclude_paths=_speech_paths_from_inputs(inputs))
        return _plan_output(state, inputs, tl, "timeline_pro")


class PlanTimelineAITransitionNode(StoryNode):
    name = "plan_timeline_ai_transition"
    display_name = "时间线编排·AI转场"
    description = "含 AI 转场的时间线规划：把 AI 生成的转场并入时间线（与 plan_timeline 平行的另一条创作路径；同样支持原声混剪）"
    required_nodes = ["speech_rough_cut", "group_clips", "generate_script",
                      "generate_voiceover", "select_BGM", "generate_ai_transition"]
    output_keys = ("timeline", "timeline_ai")
    input_schema = _obj("时间线规划（AI 转场）", _TIMELINE_PROPS)

    async def process(self, state, inputs):
        tl = await _original_timeline_or_none(self, state, inputs)
        if tl is None:
            tl = _build_timeline(
                inputs["group_clips"]["groups"],
                inputs["generate_script"]["group_scripts"],
                inputs["generate_voiceover"]["voiceover"],
                inputs["select_BGM"]["bgm"], self.settings.caps.bgm_volume,
                transition_files=inputs["generate_ai_transition"]["ai_transitions"],
                exclude_paths=_speech_paths_from_inputs(inputs))
        return _plan_output(state, inputs, tl, "timeline_ai")


# --------------------------------------------------------------------------
# 最终输出
# --------------------------------------------------------------------------

async def _localize_timeline(tl: dict[str, Any], workspace, dst_dir: Path) -> dict[str, Any]:
    """时间线里的文件引用 → 本机可读路径的**渲染期副本**。

    只有这一刻需要本机路径：持久化的时间线一律存 `obj:` 引用，所以同一份产物在别的
    实例、进程重启之后、或工作区被回收之后仍能重新出片。副本只交给渲染函数，
    从不写回 artifacts。
    """
    resolved: dict[str, str] = {}

    async def _p(value: Any) -> str:
        ref = str(value)
        if ref not in resolved:
            resolved[ref] = str(await workspace.localize_ref(ref, dst_dir))
        return resolved[ref]

    out = {**tl,
           "events": [{**ev, "path": await _p(ev["path"])} for ev in tl.get("events", [])],
           "audio_events": [{**ae, "path": await _p(ae["path"])}
                            for ae in tl.get("audio_events", [])]}
    if tl.get("overlay_events"):
        out["overlay_events"] = [{**ov, "path": await _p(ov["path"])}
                                 for ov in tl["overlay_events"] if isinstance(ov, dict)
                                 and ov.get("path")]
    if (tl.get("bgm") or {}).get("path"):
        out["bgm"] = {**tl["bgm"], "path": await _p(tl["bgm"]["path"])}
    return out


_REF_LOOKALIKE = re.compile(r"(obj:)?([A-Za-z0-9_\-./]*mat-[a-z0-9]+[A-Za-z0-9_\-./]*)")


def _object_keys_in(tl: Any) -> list[str]:
    """把时间线里所有**指向对象存储的引用**抠出来（裸键与 ``obj:`` 前缀两种都认）。"""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for v in node.values():
                walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                walk(v)
        elif isinstance(node, str):
            s = node
            if s.startswith("obj:"):
                out.append(s[4:])
            elif "/" in s and ("mat-" in s or s.startswith(("renders/", "derived/"))):
                out.append(s)

    walk(tl)
    return out


async def validate_timeline_objects(timeline: Any, storage: Any) -> None:
    """渲染前校验时间线里每个对象键**真的存在**，不存在就**立刻**报错。

    为什么要这一道（真机事故）：模型可以自己手写 ``timeline`` JSON（原声混剪时它常这么
    做，好把出镜画面钉到对应句子的原镜头时间码上）。而 ``render_video`` 原先对手写的
    timeline **逐字使用、不校验**——于是键写错要等到渲染器深处才炸：

        对象不存在：users/u-d9a478c9a6d7/convs/d2ef8d12…/mat-0fe987.mp3

    BGM 其实来自**音乐库**（另一个 owner / 另一个会话），真键是
    ``users/u-bgm-library/convs/c-bgm-library/mat-0fe987.mp3``；模型照抄了另外两条
    同会话素材的样式，把 BGM 也套上了当前会话前缀。渲染跑了十分钟才失败，
    而且报错只说"对象不存在"，不说"你要的其实是哪个键"。

    所以这里：一次 HEAD 就能拦下，并把**正确的键**一并告诉模型（按素材 id 反查
    materials 表），让它一次改对而不是猜。
    """
    if not timeline or storage is None:
        return
    keys = _object_keys_in(timeline)
    if not keys:
        return
    objects = getattr(storage, "objects", None)
    if objects is None or not hasattr(objects, "head"):
        return
    bad: list[tuple[str, str]] = []
    for key in dict.fromkeys(keys):          # 去重，保持顺序
        try:
            if await objects.head(key) is not None:
                continue
        except Exception:  # noqa: BLE001 - 探测失败不当作"不存在"，交给渲染阶段
            continue
        # 反查正确的键：键里通常带 mat-xxxxxx 这个素材 id
        hint = ""
        m = re.search(r"(mat-[a-z0-9]+)", key)
        if m:
            try:
                row = await storage.materials.get(m.group(1))
            except Exception:  # noqa: BLE001
                row = None
            real = str((row or {}).get("object_key") or "")
            if real and real != key:
                hint = f"（素材 {m.group(1)} 的真实对象键是：{real}）"
        bad.append((key, hint))
    if bad:
        lines = [f"  · {k}{h}" for k, h in bad]
        raise ValueError(
            "时间线里有对象键**不存在于对象存储**，渲染会失败，先改掉再提交：\n"
            + "\n".join(lines)
            + "\n请用上面的真实键（素材入库/曲库返回的就是它），不要按当前会话前缀拼。")


def resync_original_audio_timeline(tl: Any) -> int:
    """原声混剪时间线：把出镜画面的源时刻**重新钉到声音的源时刻**上。返回改了几段。

    为什么渲染前必须做这一道（真机事故，用户报了两次「音画不同步」）：
    模型可以**自己手写整个 timeline** 再直接交给 render_video（走 ``inputs["timeline"]``），
    那条路径逐字使用、不经过 ``_build_original_timeline``。而模型是按「句子的原始镜头
    时间码」切画面、按「ASR 段落的音频时间码」排声音——**两套时间轴并不重合**，
    于是每个出镜段的偏移各不相同（实测 −4.07 / +1.90 / −33.97 / +6.41 / −14.01 秒…），
    嘴型必然对不上。修 builder 修不了手写路径，所以这道校准放在**渲染前**，
    两条路径都覆盖。

    判据只用时间线自身：画面段与声音段同源（同一 path）时，
    该画面的 ``src_start`` 必须等于「该墙壁时刻声音正在播的源时刻」。
    不满足就按声音改画面（声音是口播的时间基准，画面跟着它才对得上嘴）。
    """
    if not isinstance(tl, Mapping):
        return 0
    events = tl.get("events")
    audios = tl.get("audio_events")
    if not isinstance(events, list) or not isinstance(audios, list):
        return 0
    # 声音段：与画面同源的才参与（同一素材才有"嘴型"可言）
    spans = []
    for a in audios:
        if not isinstance(a, Mapping):
            continue
        s, e = a.get("start"), a.get("end")
        ss = a.get("src_start")
        if s is None or e is None or ss is None:
            continue
        spans.append((float(s), float(e), float(ss), str(a.get("path") or "")))
    if not spans:
        return 0

    def voice_at(wall: float, path: str):
        for s, e, ss, p in spans:
            if p == path and s <= wall < e:
                return ss + (wall - s)
        return None

    changed = 0
    picture = list(events) + [o for o in (tl.get("overlay_events") or []) if isinstance(o, dict)]
    for ev in picture:
        if not isinstance(ev, dict):
            continue
        if str(ev.get("manual") or "") == te.MANUAL_MARK:
            continue                     # 用户亲手拧过取景/声音的段：不替他改回去
        path = str(ev.get("path") or "")
        s, e = ev.get("start"), ev.get("end")
        if s is None or e is None:
            continue
        want = voice_at(float(s), path)
        if want is None:
            continue                     # 这一段的画面不来自口播素材（空镜），不动它
        cur = ev.get("src_start")
        if cur is not None and abs(float(cur) - want) < 0.01:
            continue                     # 已经对齐
        ev["src_start"] = round(want, 3)
        ev["src_end"] = round(want + max(0.0, float(e) - float(s)), 3)
        changed += 1
    return changed


def resolve_overlay_anchors(tl: Any, anchors: Any, *, media_paths: Any = None) -> int:
    """把 ``overlay_events[].segments`` 里的转写段 id 换成输出时间轴上的秒。返回解析了几层。

    为什么要有它（借 chengfeng-videocut 的「绑词不绑秒」）：覆盖层的意图是
    「讲到这句话时把画面换成风景」，而这句话在哪一秒**取决于前面剪了多少**。
    模型手写秒数时，每改一次剪辑就得重算一遍坐标——这正是音画不同步的另一种形态。
    锚在段 id 上，秒数由这一道现算，剪掉的段落自动不占位置。

    映射只用时间线自身：id 的源时间窗（ASR 的 ``start``/``end``，源片秒）落在输出轴上的
    哪一段——先按 ``audio_events``（原声混剪时「这句话正在被播」就是这句话的位置），
    再按 ``events``（配音模式下声音是念稿，只有画面在这几秒放这段源片）。
    两条轨都没有这个源窗口时才报错，而不是安静地盖在错误的位置。
    """
    if not isinstance(tl, dict):
        return 0
    overlays = tl.get("overlay_events")
    if not isinstance(overlays, list) or not overlays:
        return 0

    by_id = {str(a.get("id")): a for a in (anchors or [])
             if isinstance(a, Mapping) and a.get("id")}

    def _spans(items: Any) -> list[tuple[str, float, float, float, float]]:
        out = []
        for it in items or []:
            if not isinstance(it, Mapping) or it.get("start") is None:
                continue
            s = float(it["start"])
            e = float(it["end"]) if it.get("end") is not None else s + float(it.get("duration") or 0)
            ss = float(it.get("src_start") or 0.0)
            se = float(it["src_end"]) if it.get("src_end") is not None else ss + (e - s)
            out.append((str(it.get("path") or ""), s, e, ss, se))
        return out

    # 两条可对上的轨：声音（原声混剪时这句话正在被播）与画面（配音模式下这句话的画面在放）。
    voice_spans = _spans(tl.get("audio_events"))
    pic_spans = _spans(tl.get("events"))
    single_path = {p for p, *_ in voice_spans} or {p for p, *_ in pic_spans}
    resolved = 0

    def _clip_path(clip_id: str) -> str:
        p = str((media_paths or {}).get(clip_id) or "")
        if p:
            return p
        if len(single_path) == 1:
            return next(iter(single_path))      # 只有一个声源时不必再认素材编号
        raise ValueError(
            f"覆盖层的锚点段落属于素材「{clip_id}」，但时间线里认不出它的对象键"
            f"（时间线里有 {sorted(single_path)}）。"
            "请在 overlay 里改用 start/end 显式秒数，或先 load_media 让素材编号可用。")

    def _output_window(anchor: Mapping) -> tuple[float, float] | None:
        src0, src1 = float(anchor["start"]), float(anchor["end"])
        path = _clip_path(str(anchor.get("clip") or ""))
        for spans in (voice_spans, pic_spans):   # 先声音，再画面
            hits = []
            for p, s, e, ss, se in spans:
                if p != path:
                    continue
                o0, o1 = max(src0, ss), min(src1, se)
                if o1 > o0:
                    hits.append((s + (o0 - ss), s + (o1 - ss)))
            if hits:
                return min(h[0] for h in hits), max(h[1] for h in hits)
        return None

    for i, ov in enumerate(overlays, 1):
        if not isinstance(ov, dict):
            continue
        ids = [str(x) for x in (ov.get("segments") or [])]
        if not ids:
            continue                             # 显式秒数写法，原样交给渲染
        windows = []
        missing = []
        for sid in ids:
            anchor = by_id.get(sid)
            if anchor is None:
                missing.append(sid)
                continue
            win = _output_window(anchor)
            if win is None:
                missing.append(
                    f"{sid}（声音轨和画面轨都没有源片 "
                    f"{anchor.get('start')}~{anchor.get('end')} 秒这一段"
                    f"（按 {Path(str(_clip_path(str(anchor.get('clip') or '')))).name} 找），"
                    f"多半已被剪掉）")
                continue
            windows.append(win)
        if missing:
            real = ", ".join(sorted(by_id)[:12])
            raise ValueError(
                f"第 {i} 个覆盖层（overlay_events[{i - 1}]）的锚点认不出来："
                + ", ".join(missing)
                + f"\nasr 段里真实存在的 id 是：{real or '（本轮没跑 asr，所以一个也没有）'}"
                + "\n锚点必须逐字取自 asr 返回的 asr_segments[].id；"
                  "确实要按秒盖，就在这个覆盖层里直接写 start/end，别写 segments。")
        ov["start"] = round(min(w[0] for w in windows), 3)
        ov["end"] = round(max(w[1] for w in windows), 3)
        ov.setdefault("src_start", 0.0)
        if ov.get("src_end") is None:
            ov["src_end"] = round(float(ov["src_start"]) + (ov["end"] - ov["start"]), 3)
        ov.setdefault("fit", "cover")
        resolved += 1
    return resolved


SYNC_TOLERANCE_SEC = 0.25   # 音画同步闸值：证据账判「达标」用的就是这一个数，别在两处写两份


def _av_spans(tl: Any) -> list[tuple[float, float, float, str]]:
    """声音段的 (输出起, 输出止, 源起, 引用)——同步闸与手改记账共用这一份读数。

    两处各写一遍的话，「闸判的」与「账上说的」迟早不是同一件事（真机栽过的老路）。
    """
    out: list[tuple[float, float, float, str]] = []
    for a in (tl.get("audio_events") or []) if isinstance(tl, Mapping) else []:
        if not isinstance(a, Mapping):
            continue
        s, e, ss = a.get("start"), a.get("end"), a.get("src_start")
        if s is None or e is None or ss is None:
            continue
        out.append((float(s), float(e), float(ss), str(a.get("path") or "")))
    return out


def manual_sync_notes(tl: Any) -> list[str]:
    """被用户亲手拧过、同步闸与自动校准因此**不再管**的段 → 一行行说明。

    为什么单独成账：「闸不判」与「闸判过、没问题」是两句不同的话。混在一起就等于
    替用户的手改背书，而下一次他听到的仍是那句「严格音画同步」。
    """
    if not isinstance(tl, Mapping):
        return []
    spans = _av_spans(tl)
    voice_paths = {p for *_, p in spans if p}

    def _voice_src_at(wall: float, path: str):
        for s, e, ss, p in spans:
            if p == path and s <= wall < e:
                return ss + (wall - s)
        return None

    notes: list[str] = []
    for label, key in (("画面", "events"), ("覆盖层", "overlay_events")):
        for i, ev in enumerate(tl.get(key) or [], 1):
            if not isinstance(ev, Mapping) or str(ev.get("manual") or "") != te.MANUAL_MARK:
                continue
            path = str(ev.get("path") or "")
            if path not in voice_paths or ev.get("start") is None:
                continue                     # 不同源（空镜/盖层素材）：本来就没有嘴可对
            wall = float(ev["start"])
            v = _voice_src_at(wall, path)
            detail = (f"画面取源 {float(ev.get('src_start') or 0.0):.2f}s，"
                      f"而该素材自己的声音在这一秒播到 {v:.2f}s，"
                      f"差 {abs(float(ev.get('src_start') or 0.0) - v):.2f}s"
                      if v is not None else "这一秒没有它自己的声音在播")
            notes.append(f"第 {i} 段{label}按用户手改，同步闸与渲染前校准都不再管它"
                         f"（{detail}）——嘴型对不对只能人眼验")
    for i, a in enumerate(tl.get("audio_events") or [], 1):
        if not isinstance(a, Mapping) or str(a.get("manual") or "") != te.MANUAL_MARK:
            continue
        rng = (f"源区间 {float(a.get('src_start') or 0.0):.2f}~"
               f"{float(a.get('src_end') or 0.0):.2f}s"
               if a.get("src_start") is not None else "没写源区间")
        vol = f"、音量 {float(a.get('volume') or 1.0):.2f}×" if a.get("volume") is not None else ""
        notes.append(f"第 {i} 段声音按用户手改（{rng}{vol}），画面会按它重新对齐")
    return notes


def av_sync_check(tl: Any, *, tolerance: float = SYNC_TOLERANCE_SEC) -> tuple[float, list[str]]:
    """渲染前的同步闸：返回 (最大偏差秒数, 违规说明清单)。

    和 ``resync_original_audio_timeline`` 的分工：那道**修**它认得出的错位，
    这道**拦**它认不出的。少了这一道，校准就是静默放行——模型换一种写法
    （口播素材的画面落在没有它声音的位置、或原声模式压根没排声音段），
    错位照样出片，而回给用户的还是那句「严格音画同步」。真机为这句话烧了
    六次 40 轮预算，用户第三次报同一件事时才查出根因。

    只判**有嘴型可言**的段：画面素材同时出现在声音段里（同源）才要求对齐；
    空镜（不同源）不动——它没有嘴可对。
    用户亲手拧过的段（``manual`` = 按用户手改）也不动：那是 D4 拍板的「闸不再管它」，
    它改由 :func:`manual_sync_notes` 如实记进证据账，而不是悄悄从判据里消失。
    """
    if not isinstance(tl, Mapping):
        return 0.0, []
    events = tl.get("events") or []
    spans = _av_spans(tl)
    voice_paths = {p for *_, p in spans if p}

    def _oncam(items: Any, label: str) -> list[tuple[int, str, dict]]:
        """带上**原始序号**：跳过手改/不同源段之后重新从 1 数，用户就会按序号找不到那一段。"""
        return [(i, label, ev) for i, ev in enumerate(items or [], 1)
                if isinstance(ev, dict) and str(ev.get("path") or "") in voice_paths
                and str(ev.get("manual") or "") != te.MANUAL_MARK
                and ev.get("start") is not None and ev.get("src_start") is not None]

    oncam = _oncam(events, "画面") + _oncam(tl.get("overlay_events"), "覆盖层")
    if not spans:
        if str(tl.get("mode") or "") == "original_audio" and events:
            return 0.0, [f"原声混剪（mode=original_audio）却没排任何声音段"
                         f"（audio_events 缺失或为空），却有 {len(events)} 个画面段"
                         f"——口播素材上屏时无从判断嘴型，等于盲排"]
        return 0.0, []

    def voice_at(wall: float, path: str) -> float | None:
        for s, e, ss, p in spans:
            if p == path and s <= wall < e:
                return ss + (wall - s)
        return None

    worst = 0.0
    bad: list[str] = []
    for idx, label, ev in oncam:
        s, e = float(ev["start"]), float(ev["end"])
        path = str(ev.get("path") or "")
        reported = False       # 同一段的起点/终点是同一个错位，只报一条，但两点都要测偏差
        for point, wall in (("起点", s), ("终点", max(s, e - 0.01))):
            v = voice_at(wall, path)
            if v is None:
                bad.append(f"第 {idx} 段{label}（输出 {s:.2f}–{e:.2f} 秒）用的是口播素材，"
                           f"但{point} {wall:.2f} 秒处没有它自己的声音在播"
                           f"——画面与声音不同源，嘴型必然对不上")
                break
            drift = abs(float(ev["src_start"]) + (wall - s) - v)
            worst = max(worst, drift)
            if drift > tolerance and not reported:
                bad.append(f"第 {idx} 段{label}（输出 {s:.2f}–{e:.2f} 秒）在{point} {wall:.2f} 秒处"
                           f"比声音早/晚 {drift:.2f} 秒：画面取源时刻 "
                           f"{float(ev['src_start']) + (wall - s):.2f}，"
                           f"而此刻声音正播到源时刻 {v:.2f}")
                reported = True
    return worst, bad


def _span_end(item: Mapping[str, Any]) -> float:
    """一段的结束秒：配音段只带 duration，其余带 end——两种写法都要认。"""
    end = item.get("end")
    if end is None:
        end = float(item.get("start") or 0.0) + float(item.get("duration") or 0.0)
    return float(end)


def _track_ledger(items: Any) -> dict[str, Any]:
    """一条轨的账：几段、总共多少秒、铺到第几秒、中间有哪些空洞。"""
    spans = sorted((float(x.get("start") or 0.0), _span_end(x))
                   for x in (items or []) if isinstance(x, Mapping))
    seconds = round(sum(max(0.0, e - s) for s, e in spans), 3)
    gaps: list[list[float]] = []
    covered = 0.0
    for s, e in spans:
        if s - covered > 0.05:
            gaps.append([round(covered, 3), round(s, 3)])
        covered = max(covered, e)
    return {"segments": len(spans), "seconds": seconds,
            "reaches": round(covered, 3),
            "gaps": [[a, b] for a, b in gaps if b - a > 0.05]}


def render_plan(tl: dict[str, Any]) -> dict[str, Any]:
    """出片计划：这份时间线**将要**渲成什么样（dry-run 的正文，一个像素都不渲）。

    与 ``timeline_digest`` 的分工：digest 是渲完之后入库的指纹，plan 是渲之前给
    人看的那一眼。两者读的是同一份时间线，所以 dry-run 的 sha16 与真渲成片的
    sha16 相等——「看到的即是渲出来的」这句话因此可核对，不用信措辞。

    纯函数、不碰字节；输出一律不出现本机路径（只留文件名）。
    """
    overlays = [o for o in (tl.get("overlay_events") or []) if isinstance(o, Mapping)]
    subs = [s for s in (tl.get("subtitles") or []) if isinstance(s, Mapping)]
    bgm = tl.get("bgm") if isinstance(tl.get("bgm"), Mapping) else None
    return {
        "duration": round(float(tl.get("duration") or 0), 3),
        "resolution": f"{tl.get('width') or 1280}x{tl.get('height') or 720}",
        "fps": tl.get("fps") or 25.0,
        "mode": str(tl.get("mode") or "voiceover"),
        "picture": _track_ledger(tl.get("events")),
        "voice": _track_ledger(tl.get("audio_events")),
        "subtitles": {**_track_ledger(subs),
                      "sample": [str(s.get("text") or "") for s in subs[:3]]},
        "overlays": [{
            "at": [round(float(o.get("start") or 0), 3), round(_span_end(o), 3)],
            "anchors": [str(x) for x in (o.get("segments") or [])],
            "source": Path(str(o.get("path") or "")).name,
            "fit": str(o.get("fit") or "cover"),
            "src_window": [round(float(o.get("src_start") or 0.0), 3),
                           round(float(o.get("src_end") or 0.0), 3)]
            if o.get("src_start") is not None or o.get("src_end") is not None else None,
            "audio": False,      # 覆盖层永远静音，这里如实记下
        } for o in overlays if o.get("start") is not None],
        "transitions": sum(1 for e in (tl.get("events") or [])
                           if isinstance(e, Mapping) and e.get("kind") == "transition"),
        "bgm": ({"volume": round(float(bgm.get("volume") or 0), 2),
                 "offset_sec": round(float(bgm.get("offset_sec") or 0), 3),
                 "asset": Path(str(bgm.get("path") or "")).name} if bgm else None),
        # 手改段：闸「不判」的每一段都要在这里露出来，而不是从账上消失（见 manual_sync_notes）
        "manual": manual_sync_notes(tl),
    }


SEG_ID_FIELDS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # (列表键, id 前缀, 参与哈希的字段)  —— 刻意**不含** start/end：
    ("events", "ev", ("path", "src_start", "src_end", "kind")),
    ("audio_events", "au", ("path", "src_start", "src_end", "duration")),
    ("subtitles", "su", ("text", "style")),
    ("overlay_events", "ov", ("path", "text", "kind", "segments")),
)


def _seg_num(v: Any) -> str:
    """把秒数归一成固定精度字符串：12 与 12.0 与 "12.000" 必须算同一段。"""
    if isinstance(v, (list, tuple)):
        return ",".join(_seg_num(x) for x in v)
    if v is None:
        return ""
    try:
        return f"{float(v):.3f}"
    except (TypeError, ValueError):
        return str(v)


def _seg_id(prefix: str, fields: tuple[str, ...], item: Mapping[str, Any]) -> str:
    raw = "|".join(_seg_num(item.get(k)) for k in fields)
    return f"{prefix}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"


def assign_segment_ids(tl: Any) -> int:
    """给时间线每一段打上**稳定 id**（原地改写），返回打标条数。

    为什么必须有它（口播链选区改的地基）：命中表要说「你点的这一块是哪一段」、切片缓存
    要说「这一段的字节还能复用」、补丁指针要说「要改的是那一段的 src_end」——三者都
    要一个**跨渲染认得出同一段**的名字。原先的 events 只有位置，没有身份：前端拖一次
    顺序，按下标寻址的一切（缓存键、上一版补丁的指针、命中表的行）全部错位，改一句
    字幕会把无关的段一起重烧。

    所以 id 由**内容**算、不由位置算：path + 源区间（画面段）/ 文本（字幕段）。
    推导出的区间：
    · 拖拽改顺序 → 内容没变 → id 不变（缓存仍命中）。
    · 改源区间或换素材 → 内容变了 → id 变了 → 那一段必然重烧，别的段不受牵连。
    · 两段内容完全相同（空镜循环铺满会造出这种段）→ 加 #2/#3 后缀区分；它们字节相同，
      后缀在两份相同内容之间怎么分配都不影响正确性。

    必须在 `_localize_timeline` **之前**调用：本地化把对象键换成本机路径，之后再算
    就和重启后/另一台实例算出的 id 不一致，缓存与指针都会失配。
    """
    if not isinstance(tl, dict):
        return 0
    total = 0
    for key, prefix, fields in SEG_ID_FIELDS:
        items = tl.get(key)
        if not isinstance(items, list):
            continue
        seen: dict[str, int] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            base = _seg_id(prefix, fields, item)
            n = seen.get(base, 0) + 1
            seen[base] = n
            item["id"] = base if n == 1 else f"{base}#{n}"
            total += 1
    return total


def timeline_digest(tl: Any, *, max_drift: float, resynced: int) -> dict[str, Any]:
    """「实际被渲染的那一版」时间线的指纹，落进成片产物。

    为什么要它：真机用户三次报「音画不同步」，而我们手里只有 render_jobs.result 的
    duration/title——看不出当时那份时间线到底怎么排的、偏差多大，只能靠猜。有了
    指纹，「这版出镜 5 段、最大偏差 0.00 秒」就是可自证的记录，不是模型的措辞。
    """
    return {
        "sha16": hashlib.sha256(json.dumps(
            tl, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16],
        "mode": str(tl.get("mode") or "") if isinstance(tl, Mapping) else "",
        "video_segments": len(tl.get("events") or []) if isinstance(tl, Mapping) else 0,
        "audio_segments": len(tl.get("audio_events") or []) if isinstance(tl, Mapping) else 0,
        "overlay_segments": len(tl.get("overlay_events") or []) if isinstance(tl, Mapping) else 0,
        "max_av_drift_sec": round(float(max_drift), 3),
        "resynced_segments": int(resynced),
    }


EVIDENCE_LEVELS = ("machine", "byte", "frame", "listening", "eyeball")
EVIDENCE_LABELS = {"machine": "机器算过", "byte": "量过字节",
                   "frame": "抽帧看过", "listening": "只有人耳",
                   "eyeball": "只有人眼"}


def _ev(claim: str, level: str, *, verified: bool, proof: str = "") -> dict[str, Any]:
    """一条证据：主张 + 哪类证据能了结它 + 这一次到底拿到没有。"""
    return {"claim": claim, "level": level, "label": EVIDENCE_LABELS[level],
            "status": "verified" if verified else "UNVERIFIED",
            "proof": proof if verified else (proof or "这一条没验")}


def _frame_spotcheck(path: Path, duration: float, dst_dir: Path) -> dict[str, Any]:
    """从**渲好的成片**里真取几帧：判「不是黑屏」与「画面在动」。

    为什么值得花这几百毫秒：证据分级里 `frame` 是机器能够到的最高一级——时间线算得再对，
    也只证明「我打算这么排」；黑屏、定格、整片没画面这类事故只有像素知道。
    用 ffmpeg 出灰度裸流而不是装图片库：一帧就是 w*h 个字节，均值和指纹在 Python 里算，
    不新增依赖。

    取样点必须落在**真实存在的帧**上：``duration`` 是容器的时长，最后一帧的 PTS 是
    ``duration - 1/fps``，所以 ``0.85 × duration`` 在低帧率短片里会落在那之后——
    ``-ss`` 把没有 PTS ≥ 该时刻的帧全丢掉，ffmpeg 退出码 0 却什么都不输出。
    这里不把它当"抽帧失败"（那样整条证据链就降级了），而是先按帧率把点夹回最后一帧；
    夹取后若两个点撞到一起就只留一个（同一点抽两次没有意义）。
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    info = mediaops.probe(str(path))
    dur = float(duration or info.get("duration") or 0.0)
    fps = float(info.get("fps") or 0.0)
    if dur < 0.8 or fps <= 0:
        times = [0.0]
    else:
        last = max(dur - 1.0 / fps, 0.0)        # 最后一个真实存在的帧
        # 取到毫秒要**向下**取整：最后一帧的 PTS 常是 0.66667 这种除不尽的数，
        # 四舍五入成 0.667 就又跑到它后面去了（实测：那样第 3 帧照样取不到）。
        times = list(dict.fromkeys(
            int(min(dur * f, last) * 1000) / 1000.0 for f in (0.15, 0.5, 0.85)))
    luma: list[float] = []
    fingerprints: list[str] = []
    for i, t in enumerate(times):
        raw = dst_dir / f"spot_{i}.gray"
        mediaops.ffmpeg("-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                        "-vf", "format=gray", "-f", "rawvideo", str(raw), timeout=120)
        data = raw.read_bytes()
        raw.unlink(missing_ok=True)
        if not data:
            raise MediaError(f"第 {i + 1} 帧（{t}s）取出来是空的")
        luma.append(round(sum(data) / len(data), 2))
        fingerprints.append(hashlib.sha256(data).hexdigest()[:12])
    black = [i for i, v in enumerate(luma) if v < 6.0]
    return {"at": times, "luma": luma, "black_indices": black,
            # 只有一个取样点时"互不相同"是白给的：一张帧谈不上动没动。**未判**，
            # 不许拿它当"画面在动"的证据（同判据：未判 ≠ 通过）。
            "distinct": len(fingerprints) >= 2
                        and len(set(fingerprints)) == len(fingerprints),
            "min_luma": min(luma)}


def evidence_ledger(plan: Mapping[str, Any], *, worst_drift: float, resynced: int,
                    bgm: bool = False, probed: Mapping[str, Any] | None = None,
                    frames: Mapping[str, Any] | None = None,
                    frame_reason: str = "") -> list[dict[str, Any]]:
    """这盘片子**能被证明到什么程度**，逐条落成账（渲染产物与渲染任务里都留一份）。

    为什么要它（借来的第三条）：模型和用户拿到的都只是一句「渲染完成」，而「完成」底下
    混着三种完全不同的东西——按数据算出来的、量过真实字节/像素的、以及机器压根验不了的
    （听感、字幕好不好看、盖上去的是不是你要那张）。不分级就等于让前两类替第三类背书，
    而第三次报「音画不同步」时手里没有任何一条可核对的记录。

    规则只有一条：**没做的那一步不许出现在 verified 里**。拿不到的证据写明为什么拿不到。
    """
    tol = SYNC_TOLERANCE_SEC
    led: list[dict[str, Any]] = [
        _ev(f"成片按这份编排排：总长 {plan['duration']}s、画面 {plan['picture']['segments']} 段/"
            f"{plan['picture']['seconds']}s、声音 {plan['voice']['segments']} 段/"
            f"{plan['voice']['seconds']}s、字幕 {plan['subtitles']['segments']} 条",
            "machine", verified=True,
            proof="render_plan 与 timeline_digest 读同一份时间线（sha16 可核对）"),
        _ev(f"音画同步：出镜画面的源时刻与同一时刻声音的源时刻最大偏差 "
            f"{round(float(worst_drift), 3)}s（闸值 {tol}s）"
            + (f"，渲染前自动钉回 {resynced} 段" if resynced else ""),
            "machine", verified=abs(float(worst_drift)) <= tol,
            proof="av_sync_check 在渲染前对最终时间线算的数；"
                  "它验的是**时间码**，嘴型像不像仍要人看"),
    ]
    # 手改段一条一个 UNVERIFIED：闸对它「不判」，不是「判过没问题」。把这一条塞进
    # verified 那一堆，就是替用户的手改背书。
    for note in (plan.get("manual") or []):
        led.append(_ev(note, "eyeball", verified=False,
                       proof="按用户手改的段：同步闸与渲染前校准都让路，"
                             "机器不再替它判断，只能人眼/人耳验"))
    led.append(
        _ev("声音有静音空档：" + ("、".join(f"{a}~{b}s" for a, b in plan["voice"]["gaps"][:4])
                                  if plan["voice"]["gaps"] else "无（排满了）"),
            "machine", verified=True, proof="按 audio_events 的墙壁区间算"),
    )
    if plan["overlays"]:
        led.append(_ev(
            "覆盖层落点：" + "；".join(f"第 {i} 层盖 {o['at'][0]}~{o['at'][1]}s"
                                       f"（锚 {','.join(o['anchors']) or '秒数写法'}）"
                                       for i, o in enumerate(plan["overlays"], 1)),
            "machine", verified=True,
            proof="resolve_overlay_anchors 按 asr 段 id 现算，主轨画面与声音都未改动"))
    if bgm:
        led.append(_ev(f"配乐音量 {plan['bgm']['volume'] if plan['bgm'] else '—'}"
                       "（相对人声，非听感判断）", "machine", verified=True,
                       proof="按时间线里的音量系数记录"))

    if probed is not None:
        led.append(_ev(f"成片字节真实存在：{probed['duration']}s / "
                       f"{probed['width']}x{probed['height']} / "
                       f"{'含音轨' if probed.get('has_audio') else '无音轨'}",
                       "byte", verified=True, proof="ffprobe 渲好的那个文件"))
        led.append(_ev("成片确实有声音轨（不是排了声音却导出静音文件）", "byte",
                       verified=bool(probed.get("has_audio")),
                       proof="ffprobe 的流清单"
                             + ("" if probed.get("has_audio") else "：这条时间线没排出声音")))
    else:
        led.append(_ev("成片字节（时长/分辨率/有无音轨）", "byte", verified=False,
                       proof="还没渲——dry_run 不下载字节也不编码"))
        led.append(_ev("声音是否真的进了导出文件", "byte", verified=False,
                       proof="还没渲"))

    if frames is not None:
        led.append(_ev(f"画面不是黑屏：抽帧 {len(frames['at'])} 张，"
                       f"平均亮度最低 {frames['min_luma']}",
                       "frame", verified=not frames["black_indices"],
                       proof="ffmpeg 取 15%/50%/85% 三帧的灰度均值"
                             + (f"；第 {frames['black_indices']} 帧接近全黑"
                                if frames["black_indices"] else "")))
        led.append(_ev("画面在动（不是定格一张）", "frame", verified=frames["distinct"],
                       proof="三帧灰度数据指纹"
                             + ("互不相同" if frames["distinct"] else "完全相同——像定格")))
    else:
        led.append(_ev("画面不是黑屏 / 不是定格", "frame", verified=False,
                       proof=frame_reason or "抽帧这一步没跑成（不影响成片是否存在）"))

    led += [
        _ev("听感：音量平衡、有没有爆音、口型听不听得出来", "listening", verified=False,
            proof="机器没有听觉——这一条只能你听，或换一条能听音轨的路子"),
        _ev("字幕排得对不对：有没有溢出画面、字体缺不缺、句子断得自然不自然", "eyeball",
            verified=False,
            proof="抽帧只比了亮度与指纹，读不出字；机器只知道排了 "
                  f"{plan['subtitles']['segments']} 条"),
        _ev("内容对不对题：这段画面是不是你说的那个、盖上去的是不是你要那张", "eyeball",
            verified=False, proof="机器没有对内容的判据——需要你这一眼"),
    ]
    return led


class RenderVideoNode(StoryNode):
    name = "render_video"
    display_name = "成片渲染"
    description = ("根据时间线渲染成片（固定终点）。可直接传 timeline 参数跳过规划工具，自行控制画面/字幕/转场。"
                   "渲染常在分钟级：本工具先内联等一小段时间，短片直接回成片；"
                   "返回 status=queued/running 时说明仍在跑，须继续调用 render_status"
                   "（同 artifact_id）直到 done/failed 再收尾，不要提前结束")
    required_nodes = ["plan_timeline"]
    # media_url 是一条一小时后就读不通的 presigned 直链：只回给调用方，不落进共享库
    # （读侧一律按 video 对象键现签——见 Storage.render_view 与 media_replay）
    ephemeral = ("media_url",)
    input_schema = _obj("渲染成片", {
        **_TIMELINE_PROPS,
        "timeline": {
            "type": "object",
            "description": "自定义时间线 JSON（含 events/audio_events/subtitles/overlay_events/bgm 等）；"
                           "传入后直接用这份时间线渲染，跳过 plan_timeline* 自动生成。"
                           "用于精确控制画面穿插、字幕、转场等自动规划工具搞不定的需求",
        },
        "overlay_events": {
            "type": "array",
            "description": "画面覆盖层：主轨画面与口播声音都不动，只在指定窗口上盖一层"
                           "（配「讲这句时换成风景/录屏，声音不变」这类需求）。"
                           "每项 {segments: [asr 段 id], path: 盖层素材的对象键, "
                           "fit?: cover(裁满)/contain(留边), src_start?/src_end?: 盖层素材自取源片哪一段，"
                           "缺省从 0 起取满窗口}。segments 里的 id 必须逐字取自 asr 返回的 "
                           "asr_segments[].id，秒数由系统按成片算，不要自己写；"
                           "不想锚句子时可直接写 start/end（输出秒）。覆盖层永远静音。",
            "items": {"type": "object"},
        },
        "wait_sec": {
            "type": "number",
            "description": "本次调用内联等待渲染完成的秒数（缺省用服务端 [capabilities]."
                           "render_grace_sec；上限 render_wait_max_sec）。传 0 表示只提交不等。",
        },
        "render_mode": {
            "type": "string",
            "description": "渲染路径：auto（默认，MoviePy 失败时自动依次降级为分段→降分辨率→ffmpeg 直出）/ ffmpeg（直接用 ffmpeg 兜底渲染）/"
                           "low_res（降分辨率重试 MoviePy）/"
                           "segments（按窗口渲染：每一窗的字节单独进会话缓存，改过的窗重烧、"
                           "没改的窗直接复用。第一次跑不比 auto 快——那时没有可复用的字节；"
                           "它的价值从第二版起，也是 patch_video「选区改」走的那一条）/"
                           "segmented（按 60 秒切段渲染再拼接）。auto 模式下自动降级，用了哪一档写进返回的 notes；"
                           "三档都失败才返回可选方案。",
        },
        "dry_run": {
            "type": "boolean",
            "description": "只要出片计划、不要渲：把真渲染会跑的每一道校验（锚点换算、音画同步校准与闸门、"
                           "对象键是否存在、覆盖层窗口）全跑一遍，回一份「将要渲成什么样」的账"
                           "（时长/段数/字幕/覆盖层盖在哪几秒/会被拦下的原因），"
                           "不下载字节、不编码、不写渲染任务、不产出成片。"
                           "改完编排想确认渲得出来、或想核对盖了哪几秒，但不想再等一次渲染时用。",
        },
    })

    async def process(self, state, inputs, *, base_film: Path | None = None,
                      rebuild_ids: set[str] | None = None,
                      base_doc: Mapping[str, Any] | None = None):
        # ``base_film`` 只由 ``PatchVideoNode`` 传：那是「上一版成片的本机文件」，让没被
        # 改动的窗口直接从旧片切，而不必回源片重烧。整片出片那一路永远是 None。
        # ``rebuild_ids`` 是配套的「哪些窗口**不许**从旧片切」——旧片里那一窗烙的还是
        # 改之前的字幕/画面，切过来就等于把用户的改动抹掉。
        # ``base_doc`` 是比它更可靠的同一件事：上一版成片**对应的那份时间线**。渲染前
        # 还有校准与重新打段 id 两道（见下方 assign_segment_ids 的位置），改过的窗口
        # 因此可能换个名字，按改前那份表点名的 id 就会漏掉它。
        store = state.store
        # 自定义时间线优先：agent 手写的时间线直接用，绕过规划工具
        tl = inputs.get("timeline")
        if not tl:
            # 终止路径三选一：优先专业版/AI 转场版，回退基础版
            for key, field_name in (("plan_timeline_ai_transition", "timeline_ai"),
                                    ("plan_timeline_pro", "timeline_pro"),
                                    ("plan_timeline", "timeline")):
                payload = await store.get(key) or {}
                tl = payload.get(field_name)
                if tl:
                    break
        if not tl:
            raise ValueError("render_video：没有 timeline 参数，Store 中也没有任何时间线产物")
        title = (await store.get("generate_script") or {}).get("title", "未命名")

        # 空产物名的归一必须与 artifacts 表、workspace 目录一致（都是 '_default'）：
        # 同一次运行在 render_jobs 与 artifacts 里要能用同一个 artifact_id 对上。
        artifact = state.artifact_id or "_default"
        sess = state.session_id
        jobs = self.storage.render_jobs
        dry = _flag_on(inputs.get("dry_run")
                       if inputs.get("dry_run") is not None
                       else (state.flags.get("dry_run") if getattr(state, "flags", None) else None))
        # open 回带**本次尝试的令牌**：后面所有写（进度/成功/失败）都带上它，
        # 令牌一旦被换掉（判死、重开），本次的迟到写就自动作废。
        # dry_run 不开任务行：它不是一次渲染，留下一行 running/queued 反而会被
        # 看门狗判停滞、被界面当成「正在出片」。
        row = None if dry else await jobs.open(sess, artifact)
        attempt = str((row or {}).get("attempt") or "")
        # 覆盖层锚点：segments 里写的是 asr 段 id，渲染只认秒——这一步把 id 换成
        # 「这句话在成片时间轴上的位置」（见 resolve_overlay_anchors）。放在校准之前，
        # 因为校准要按秒判断嘴型；认不出的 id 在这里就报错，不带病渲染。
        if inputs.get("overlay_events"):
            # 参数传入的覆盖层直接盖到这份时间线上：主轨仍是 builder 排好的那一版，
            # 模型不必为了加一层画面而重写成千上百个手写秒数。
            tl = {**tl, "overlay_events": [dict(o) for o in inputs["overlay_events"]
                                           if isinstance(o, Mapping)]}
        anchors = (await store.get("asr") or {}).get("asr_segments") or []
        media_paths = {m.get("id"): m.get("path") for m in
                       ((await store.get("load_media") or {}).get("media") or [])}
        try:
            resolve_overlay_anchors(tl, anchors, media_paths=media_paths)
        except ValueError as exc:
            if not dry:
                await jobs.fail(sess, artifact, str(exc), attempt=attempt)
            raise
        if dry:
            return await self._dry_run(state, tl, artifact=artifact, title=title)
        # **开启任务之后**再校验对象键是否真的存在。
        #
        # 为什么放在 open 之后而不是之前：渲染失败必须留下一条 failed 的渲染任务
        # （界面与 render_status 靠它报告"这一步没成"）。若在 open 之前抛，任务压根没
        # 建立，失败就"消失"了——tests/test_render_pipeline 正是钉这条保证。
        #
        # 为什么还是要校验：模型可以自己手写 timeline（原声混剪时常这么做），
        # 而键写错原先要等渲染器深处才炸——真机实测跑了十分钟才失败，报错只说
        # 「对象不存在：…/mat-0fe987.mp3」，不说正确的是哪个键。
        # 现在一次 HEAD 就拦下，并把**真实的对象键**告诉它（见 validate_timeline_objects）。
        # 渲染前校准音画同步：模型手写的 timeline 走的是另一条路（见
        # resync_original_audio_timeline 的说明），它的出镜画面按"句子的镜头时间码"
        # 切、声音按"ASR 音频时间码"排，两套轴不重合 → 嘴型对不上。
        # 这里按声音把画面钉回去，两条路径（builder / 手写）都覆盖。
        fixed = resync_original_audio_timeline(tl)
        # 校准之后立刻验收：认不出的错位不再静默出片（见 av_sync_check）。
        worst_drift, av_bad = av_sync_check(tl)
        if av_bad:
            msg = (f"渲染前的音画同步闸拦下了这份时间线（校准已自动改回 {fixed} 段，"
                   "以下是它认不出、必须由你改对的）：\n"
                   + "\n".join(f"  · {b}" for b in av_bad[:8])
                   + "\n规则：出镜画面的 src_start/src_end 必须等于「这个输出时刻，"
                     "该素材自己的声音正在播的源时刻」。要么把出镜段挪到它自己声音"
                     "所在的窗口，要么在它没有声音的位置改用空镜（不同源素材）。")
            await jobs.fail(sess, artifact, msg, attempt=attempt)
            raise ValueError(msg)
        # 段 id 在**校准之后、本地化之前**打：校准可能改 src_start/src_end（那是段的
        # 内容，改了就该是新 id），而本地化会把对象键换成本机路径（那不是段的内容，
        # 换了不该让 id 漂移）。见 assign_segment_ids。
        assign_segment_ids(tl)
        digest = timeline_digest(tl, max_drift=worst_drift, resynced=fixed)
        # 覆盖了哪几秒：锚点算出来的窗口只有这一份，写进产物才能事后核对
        # 「用户说盖了、到底盖在哪」（本地化之后 path 会变成本机路径，那时再取就没意义了）。
        overlay_notes = [
            "第 {} 层：锚 {} → 成片 {}~{}s".format(
                i, "/".join(str(x) for x in o["segments"]), o["start"], o["end"])
            for i, o in enumerate(tl.get("overlay_events") or [], 1)
            if isinstance(o, dict) and o.get("segments")]
        if tl.get("overlay_events"):
            overlay_notes.append(
                f"共 {len(tl['overlay_events'])} 层盖在画面之上；主轨的排列与口播声音都没改动")
        # 校验对象键真的存在：一次 HEAD 就能拦下写错的键，并告诉模型正确的键
        # （见 validate_timeline_objects；这里放在 open 之后，失败才会留下 failed 记录）
        try:
            await validate_timeline_objects(tl, self.storage)
        except ValueError as exc:
            await jobs.fail(sess, artifact, str(exc), attempt=attempt)
            raise
        # 成片也落在会话工作区：MoviePy 的 temp_audio 与兜底分片因此同在工作区内（spec §6
        # 的三处媒体面污染），被引用的字节也取在这一层（render/src），失败一并回收。
        # 成功路径保留该目录——时间线里的配音/转场仍能按引用重取，但真要说得上
        # 「可复用」的是对象存储里的字节，不是这个目录。
        dst = self._work(state, "render") / f"{_safe(artifact)}.mp4"
        probe = _JobProgress(jobs, asyncio.get_running_loop(), sess, artifact, attempt)
        render_mode = (inputs.get("render_mode") or
                       (state.flags.get("render_mode") if getattr(state, "flags", None) else None) or
                       "auto")
        # 本地化会把对象键换成本机路径，而缓存键与命中表要的是「这段片子指的是哪个对象」——
        # 所以在**本地化之前**留住这一份。窗口键按它算，换台机器、换一次尝试都还能命中。
        tl_canonical = copy.deepcopy(tl)
        windowed: dict[str, Any] | None = None
        done = False
        try:
            tl = await _localize_timeline(tl, self.storage.workspace,
                                          self._work(state, "render", "src"))
            await _check_overlay_media(tl)
            moviepy_error = None
            degrade_notes: list[str] = []
            if render_mode == "ffmpeg":
                probe("ffmpeg_fallback", 60)
                await asyncio.to_thread(_render_via_ffmpeg, tl, dst, probe)
            elif render_mode == "low_res":
                tl_low = {**tl, "width": (tl.get("width") or 1280) // 2,
                          "height": (tl.get("height") or 720) // 2}
                await asyncio.to_thread(_render_with_moviepy, tl_low, dst, self.settings, probe)
            elif render_mode == "segmented":
                await asyncio.to_thread(_render_segmented, tl, dst, self.settings, probe)
            elif render_mode == "segments":
                windowed = await render_windowed(
                    tl, dst, self.settings, probe, canonical=tl_canonical,
                    cache=SegmentSliceCache(self.storage.workspace, sess),
                    base_film=base_film,
                    rebuild_ids=rebuild_ids,
                    base_doc=base_doc,
                    work=self._work(state, "render", "win"))
            else:
                try:
                    await asyncio.to_thread(_render_with_moviepy, tl, dst, self.settings, probe)
                except Exception as e:
                    moviepy_error = e
                # auto 档自动降级，不停下来让用户选：先保质量（分段，内存小），
                # 再降分辨率，最后 ffmpeg 直出保证有片。用了哪一档写进 notes 如实交代。
                # 三档全失败才回退方案（那时确实需要人来决定）。
                if moviepy_error is not None:
                    tl_low = {**tl, "width": (tl.get("width") or 1280) // 2,
                              "height": (tl.get("height") or 720) // 2}
                    ladder = [
                        ("分段渲染", lambda: _render_segmented(tl, dst, self.settings, probe)),
                        ("降分辨率重渲", lambda: _render_with_moviepy(
                            tl_low, dst, self.settings, probe)),
                        ("ffmpeg 简化直出（无转场/字幕）",
                         lambda: _render_via_ffmpeg(tl, dst, probe)),
                    ]
                    for label, fn in ladder:
                        try:
                            await asyncio.to_thread(fn)
                        except Exception:  # noqa: BLE001 - 换下一档
                            continue
                        degrade_notes.append(
                            f"MoviePy 渲染失败（{str(moviepy_error)[:120]}），已自动改用{label}出片")
                        moviepy_error = None
                        break
            if moviepy_error is not None:
                # 失败也把**回退方案**写进 render_jobs.result：渲染走的是「提交 + 轮询」，
                # 模型的视图是从这一行拼出来的，只写 error 的话选项就到不了模型
                # （真机实测：节点返回值里有完整 options，模型只看到一句错误，
                #  "失败就给可选方案"这条设计在真实路径上永远走不到）。
                fallback = {
                    "__fallback_options__": True,
                    "error": f"MoviePy 渲染失败：{str(moviepy_error)[:200]}",
                    "options": [
                        {"key": "ffmpeg", "label": "简化渲染（ffmpeg 直出）",
                         "description": "用 ffmpeg 直接切片拼接 + 混音，不做转场/字幕，保证出片"},
                        {"key": "low_res", "label": "降分辨率重试",
                         "description": "把时间线缩到一半分辨率再用 MoviePy 渲染，内存占用减半"},
                        {"key": "segmented", "label": "分段渲染",
                         "description": "把时间线按 60 秒切段分别渲染再拼接，每段内存小"},
                    ],
                    "hint": "请在计划卡中选择一个方案，系统会按你的选择重新渲染。",
                }
                await jobs.fail(sess, artifact, f"MoviePy 失败: {str(moviepy_error)[:300]}",
                                attempt or None, result=fallback)
                return fallback
            info = await asyncio.to_thread(mediaops.probe, dst)
            # 证据分级：抽帧实测这几百毫秒买的是「机器能够到的最高一级证据」。
            # 抽帧失败**不算渲染失败**（片子确实存在，字节也已经量到了），只是那两条
            # 主张降回 UNVERIFIED，并写明为什么降——不许把没做成的那步写成做过了。
            plan = render_plan(tl)
            try:
                frames = await asyncio.to_thread(
                    _frame_spotcheck, dst, float(info["duration"] or 0.0),
                    self._work(state, "render", "spot"))
                frame_reason = ""
            except Exception as exc:  # noqa: BLE001 - 证据降级，不改判这次渲染
                frames, frame_reason = None, (
                    f"抽帧这一步没跑成（{type(exc).__name__}: {str(exc)[:160]}），"
                    "所以「不是黑屏/不是定格」这两条没有像素级证据")
            object_key = f"renders/{_safe(sess)}/{_safe(artifact)}.mp4"
            await self.storage.workspace.publish(
                dst, object_key, content_type="video/mp4")
            # 编辑用的附加产物：逐窗代表帧 + 命中表（见 _publish_segment_map）。
            # 放在成片发布**之后**：这两样是给「选着改」用的，缺了只是这次不能选着改，
            # 片子本身照发；反过来（先抽帧再发成片）会让一次抽帧异常拖掉这次出片。
            seg_frames, hitmap_key, seg_notes = await self._publish_segment_map(
                state, tl_canonical, dst, sess=sess, artifact=artifact,
                windowed=windowed)
            await probe.drain()          # 迟到进度不能盖掉 done/100
            # 终态产物整份入库（不含会过期的 media_url）：提交 + 轮询的轮询端据此在
            # 任意实例、进程重启之后重建出与阻塞渲染同形状的结果。
            out = {"video": object_key, "duration": info["duration"],
                   "width": info["width"], "height": info["height"], "title": title,
                   "timeline_digest": digest,
                   "evidence": evidence_ledger(
                       plan, worst_drift=worst_drift, resynced=fixed,
                       bgm=bool(tl.get("bgm")), probed=info, frames=frames,
                       frame_reason=frame_reason),
                   "evidence_rule": "只有 status=verified 的条目能对用户声称验过；"
                                    "UNVERIFIED 的那几条要如实说没验过，别替它们背书"}
            if hitmap_key:
                # 前端画选区、补丁那一头验指纹都直读这个对象键（不经模型上下文）
                out["hitmap"] = hitmap_key
            if seg_frames:
                out["segment_frames"] = seg_frames
            if windowed is not None:
                out["segment_cache"] = {"windows": windowed["windows"],
                                        "rebuilt": windowed["rebuilt"],
                                        "reused": windowed["reused"],
                                        "planned_rebuild": windowed["planned_rebuild"],
                                        "skipped": windowed["skipped"],
                                        "ledger": windowed["ledger"]}
                out["evidence"].append(_ev(
                    f"这次按窗口渲染：{len(windowed['rebuilt'])} 窗重烧、"
                    f"{len(windowed['reused'])} 窗直接复用上一版字节"
                    + (f"、{len(windowed['skipped'])} 窗排不出画面段被跳过"
                       if windowed["skipped"] else ""),
                    "machine", verified=True,
                    proof="render_windowed 的逐窗台账（每一窗记 from=cached/base_cut/"
                          "rendered 与它自己的 cache_key，可对回命中表）"))
            mat_id, mat_note = await register_render(
                self.storage, sess, object_key, title=title,
                duration_sec=float(info["duration"] or 0.0))
            if mat_id:
                out["material_id"] = mat_id
            notes = [*degrade_notes, *overlay_notes, *seg_notes,
                     *((windowed or {}).get("degraded") or []),
                     *([mat_note] if mat_note else [])]
            if notes:
                out["notes"] = notes
            await jobs.succeed(sess, artifact, object_key, float(info["duration"]),
                               result=out, attempt=attempt or None)
            done = True
        except Exception as e:
            await probe.drain()
            await jobs.fail(sess, artifact, str(e)[:500], attempt or None)
            raise
        finally:
            if not done:
                # 只收回自己的 render/（本节点这次的渲染期副本）。material 等目录里是
                # localize_ref 取回的中转字节：删掉不影响正确性（引用在库里，用时现取），
                # 只是同会话重跑要重新下一遍源片，所以失败不顺手清它。
                self.storage.workspace.cleanup(sess, state.artifact_id, "render")
        return {**out,
                "media_url": await self.storage.objects.presign_get(object_key)}

    async def _publish_segment_map(self, state, tl: dict[str, Any], film: Path, *,
                                   sess: str, artifact: str,
                                   windowed: Mapping[str, Any] | None
                                   ) -> tuple[dict[str, str], str, list[str]]:
        """逐窗代表帧 + 命中表 → 对象存储。回 ``({窗口 id: 帧对象键}, 命中表对象键, 账)``。

        帧从**成片**抽（见 :func:`_window_frames`）：编辑器缩略图要给用户看的是「画面 +
        字幕 + 覆盖层」叠完的结果，而缓存切片是叠字幕**之前**的字节——拿后者当缩略图，
        「你看到的」和「你点到的」就对不上。

        两份产物都发在**产物作用域**下而不是缓存键下：缓存键是内容哈希，改一个字就换
        一条，拿它当缩略图地址等于用一条「下次就不存在」的引用。

        命中表里带**这一版时间线本身与它的指纹**（见 timeline_edit.build_table）：局部改
        那一头靠指纹判断这张表是不是当前这版量出来的，比对不上就拒收。

        这一切失败都只记账，不改判这次渲染——缺了它只是这次不能选着改，片子照样能看。
        """
        say: list[str] = []
        ledger = (windowed or {}).get("ledger") or []
        cache_keys = {str(r.get("id")): str(r.get("cache_key") or "") for r in ledger}
        cached = {str(r.get("id")): bool(r.get("cached")) for r in ledger}
        marks = te.window_boundaries(tl)
        ordered: list[str] = []
        for s, _e in marks:
            sid = te.window_id_at(tl, s)
            if sid not in ordered:
                ordered.append(sid)
        if not ordered:
            return {}, "", ["这份时间线排不出可点的窗口（画面轨是空的或全在同一秒）"]
        try:
            shots, frame_say = await asyncio.to_thread(
                _window_frames, tl, film, ordered,
                self._work(state, "render", "frames"))
        except Exception as exc:  # noqa: BLE001 - 整批帧抽不成，命中表照出（没有缩略图）
            shots, frame_say = {}, [f"逐窗代表帧整批没抽出来"
                                   f"（{type(exc).__name__}: {str(exc)[:120]}）"]
        say += frame_say
        refs: dict[str, str] = {}
        for sid, png in shots.items():
            key = f"renders/{_safe(sess)}/{_safe(artifact)}/frames/{_safe(sid)}.png"
            try:
                await self.storage.workspace.publish(str(png), key,
                                                     content_type="image/png")
                refs[sid] = key
            except Exception as exc:  # noqa: BLE001 - 缺一张缩略图不牵连整条片子
                say.append(f"{sid}：代表帧没发布（{type(exc).__name__}: {str(exc)[:120]}）")
        path = self._work(state, "render") / "hitmap.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(
                te.build_table(tl, frames=refs, cached=cached, cache_keys=cache_keys,
                               fade_styles=_fade_style_by_id(tl), errors=say),
                ensure_ascii=False), encoding="utf-8")
            key = f"renders/{_safe(sess)}/{_safe(artifact)}/hitmap.json"
            await self.storage.workspace.publish(str(path), key,
                                                 content_type="application/json")
            return refs, key, say
        except Exception as exc:  # noqa: BLE001 - 命中表是编辑用的附加产物
            say.append(f"命中表没落进对象存储（{type(exc).__name__}: {str(exc)[:160]}）："
                       "成片照常，但这次不能按段选着改")
            return refs, "", say

    async def _dry_run(self, state, tl: dict[str, Any], *, artifact: str,
                       title: str) -> dict[str, Any]:
        """dry_run：把渲染前的每一道校验跑一遍，只回账、不出片。

        与真渲染**共用同一批判定函数**（resync → av_sync_check →
        validate_timeline_objects → _overlay_window_issues），只改两件事：
        ① 跑在**副本**上——看一眼不该改动共享库里的时间线；
        ② 把「抛」换成「收」——dry-run 的用处正是「现在就把会被拦下的原因都告诉我」，
        抛出去只剩第一条，剩下的要再撞一次才知道。
        所以这里的账与真渲染同源：blocking 为空 = 这道闸拦不住它。
        """
        work = copy.deepcopy(tl)
        fixed = resync_original_audio_timeline(work)
        worst, av_bad = av_sync_check(work)
        # 与真渲染同一位置打标：dry-run 的 sha16 要能和真渲对上，
        # 「看到的即是渲出来的」这条核对才成立。
        assign_segment_ids(work)
        blocking = list(av_bad)
        try:
            await validate_timeline_objects(work, self.storage)
        except ValueError as exc:
            blocking.append(str(exc))
        blocking += _overlay_window_issues(work)
        plan = render_plan(work)
        warnings: list[str] = []
        if plan["picture"]["reaches"] + 0.05 < plan["duration"]:
            warnings.append(
                f"画面轨只排到 {plan['picture']['reaches']}s 而成片 {plan['duration']}s"
                f"——末尾 {round(plan['duration'] - plan['picture']['reaches'], 2)}s 会定格。")
        if plan["voice"]["segments"] == 0:
            warnings.append("这条时间线一个声音段都没排，成片是静音的。")
        for a, b in plan["voice"]["gaps"][:6]:
            warnings.append(f"声音在 {a}~{b}s 之间是空的（这段没有口播也没有配音）。")
        if fixed:
            warnings.append(f"渲染前会自动把 {fixed} 段出镜画面的源时刻按声音钉回去"
                            "（这一条不用你改，但说明画面排得歪了）。")
        return {
            # 这不是一次渲染产物：不写进 artifacts，否则下游会以为「这步已经有成片了」
            "__no_store__": True,
            "dry_run": True,
            "artifact_id": artifact,
            "title": title,
            "will_render": not blocking,
            "plan": plan,
            "evidence": evidence_ledger(
                plan, worst_drift=worst, resynced=fixed, bgm=bool(work.get("bgm")),
                frame_reason="dry_run 不编码，也就没有帧可抽（要像素级证据得真渲一次）"),
            "evidence_rule": "只有 status=verified 的条目能对用户声称验过；"
                             "UNVERIFIED 的那几条要如实说没验过，别替它们背书",
            "timeline_digest": timeline_digest(work, max_drift=worst, resynced=fixed),
            "blocking": blocking,
            "warnings": warnings,
            "not_checked": [
                "素材/盖层的源区间是否超出它的实际长度——那要把字节取回来 probe 才知道，"
                "dry-run 不下载任何字节",
                "字幕会不会溢出画面、机器上缺不缺那个字体——只有渲出来抽帧看得见",
                "听感（音量平衡、口型听不听得出来）——只有人耳",
                "实际编码耗时与文件体积——取决于当时机器负载",
            ],
            "hint": (
                "先按 blocking 逐条改对再渲：这几条真渲染会被同一道闸原样拦下。"
                if blocking else
                "这份编排渲得出来。要出片就把同一个调用去掉 dry_run 再发一次；"
                "两次的时间线指纹 sha16 相同，可拿来核对「看到的即是渲出来的」。"),
        }


class _JobProgress:
    """渲染进度探针：MoviePy 在工作线程里回调，跨线程投回事件循环写 render_jobs。

    ``attempt`` 是本次渲染的尝试令牌：写进度时带上它，令牌不符的写会被 repo 丢弃。
    渲染线程杀不掉，被看门狗判死之后它还会继续回调一段时间——不围栏的话，这些
    迟到的进度会把「已经是新一次尝试」或「已是 failed」的行改回 running。
    """

    def __init__(self, jobs: Any, loop: asyncio.AbstractEventLoop,
                 session_id: str, artifact_id: str, attempt: str = "") -> None:
        self.jobs, self.loop = jobs, loop
        self.session_id, self.artifact_id = session_id, artifact_id
        self.attempt = attempt
        self._pending: list = []

    def __call__(self, stage: str, percent: int) -> None:
        self._pending.append(asyncio.run_coroutine_threadsafe(
            self.jobs.progress(self.session_id, self.artifact_id, stage, percent,
                               self.attempt or None),
            self.loop))

    async def drain(self) -> None:
        for fut in self._pending:
            try:
                await asyncio.wrap_future(fut)
            except Exception:
                pass          # 进度是观测面，写不动不该毁掉成片
        self._pending.clear()


def _encode_logger(notify, base: int = 70, span: int = 28):
    """MoviePy 的逐帧进度 → render_jobs 的编码百分比（70→98），控制台一个字符都不打印。

    2.1.2 的 ``write_videofile`` 没有 ``progress_callback``，而 ``default_bar_logger``
    对既不是 ``"bar"`` 也不是 ``None`` 的入参原样返回——于是给一个 proglog 子类就是
    唯一能拿到「编到第几帧」的口子。这一步不是装饰：编码是整条链路里最长的一段，
    百分比钉在 70 不动和真卡死在观测面上长得一模一样，看门狗也就无从判停滞。
    """
    import proglog

    class _FrameBars(proglog.ProgressBarLogger):
        def __init__(self) -> None:
            super().__init__(min_time_interval=0.5)   # 帧号最多每半秒看一次
            self._last = -1

        def log(self, message) -> None:
            pass    # 基类把每条消息存进 self.logs：两千帧的渲染不该攒一份日志正文

        def bars_callback(self, bar, attr, value, old_value=None) -> None:
            if bar != "frame_index" or attr != "index":
                return
            total = (self.bars.get(bar) or {}).get("total") or 0
            if total <= 0:
                return
            percent = base + min(span, int(span * float(value) / total))
            if percent != self._last:
                self._last = percent
                notify("encoding", percent)

    return _FrameBars()


def _subtitle_layers(tl: dict[str, Any], size: tuple[int, int],
                     settings: Settings) -> list:
    """时间线字幕 → 与画面层并列的 TextClip 列表（一条字幕一层，绝不嵌套合成）。

    逐条嵌套 CompositeVideoClip 是这里最贵的一种写法：每个套上去的合成都要对整幅
    画面重跑一遍 PIL，五段字幕＝逐帧五遍——真机 87 秒的 1080p 片子就是这么跑到半小时的。
    """
    from moviepy import TextClip

    w, h = size
    font = str(_find_font(settings.caps.subtitle_font, settings.caps.font_dirs))
    layers = []
    requested = 0
    last_error: Exception | None = None
    for sub in tl.get("subtitles", []):
        try:
            text = sub.get("text", "")
            if not text:
                continue
            requested += 1
            # 字号与命中表算框用的是同一个函数：用户在编辑器里点中的那一行字
            # 必须就是渲出来的那一行，两处各写一遍 max(20, h//22) 迟早对不上。
            # 夹顶用**真实画布**的尺寸：low_res 那次会把高度减半，读 tl 就会算大。
            fs = int(te.subtitle_font_size({"width": w, "height": h}, sub))
            # 入口只放行 #RRGGBB 与常见颜色名（见 timeline_edit._type_check），
            # 所以这里不需要再防注入；缺省仍是白字黑边。
            look = TEXT_STYLE_LOOK.get(str(sub.get("style") or ""),
                                       TEXT_STYLE_LOOK["subtitle_clean"])
            color = str(sub.get("color") or look[0])
            where = str(sub.get("position") or "bottom")
            pos = {"top": ("center", "top"),
                   "center": ("center", "center")}.get(where, ("center", "bottom"))
            tc = TextClip(font=font, text=text[:SUBTITLE_MAX_CHARS], font_size=fs,
                          method="caption", size=(int(w * 0.9), None),
                          # moviepy 2.1.2 在 Pillow≥11 下反推 caption 高度时只取
                          # textbbox 的 bottom-top，比真实字形矮一个 descent：量出来
                          # 单行/换行的墨迹都正好顶到图最后一行（下留=0），字幕下沿
                          # 被削平。垫半个字号才画得全，顺带给出底边安全距离。
                          # 这一条垫的是**字形**，与摆在屏幕哪一头无关，所以三种位置都留。
                          margin=(0, 0, 0, fs // 2),
                          text_align="center",
                          stroke_color=look[1],
                          stroke_width=look[2],
                          color=color)
            layers.append(tc.with_start(sub["start"]).with_duration(
                max(0.2, sub["end"] - sub["start"])).with_position(pos))
        except Exception as exc:  # noqa: BLE001 - MoviePy 版本参数差异：丢字幕不丢成片
            last_error = exc
            continue
    if requested and not layers:
        # 整条字幕链一条都没生成不是「这条字幕没写好」，是字体/渲染体这类全局问题，
        # 静默吞掉的代价是成片永远没有字幕而账面一切正常（容器里就栽过这一次）。
        print(f"[storyline] 字幕 {requested} 条全部没能生成（字体={font}）："
              f"{type(last_error).__name__}: {last_error}", flush=True)
    return layers


def _flag_on(value: Any) -> bool:
    """布尔入参的稳妥读法：模型偶尔把开关写成字符串 "false"，``bool("false")`` 却是真。"""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off", "none",
                                             "否", "不", "假")
    return bool(value)


def new_patch_scope_id() -> str:
    """局部改要落进的新产物作用域号：``p`` + 8 位十六进制。

    为什么单源：渲染任务行、成片字节、命中表、代表帧全都按 ``artifact_id`` 落位，而
    执行位（``RenderDispatcher.submit``）**在提交那一刻**就得决定这一行开在哪个键上，
    比节点体分叉出号早。这个号因此有两个出产的人：分叉那一步，和 MCP 入口在提交前的
    预发（见 ``server.py`` 的 ``forks_artifact_scope``）。两处一旦漂开格式，就是
    「任务行开在 A、终态写在 B」——轮询端等不到终态，看门狗把一次成功的局部改判成失败。
    """
    return f"p{uuid.uuid4().hex[:8]}"


def _overlay_window_issues(tl: dict[str, Any]) -> list[str]:
    """覆盖层里**不碰字节就能判出**的问题（dry-run 与真渲染共用这一份判据）。"""
    total = float(tl.get("duration") or 0)
    bad: list[str] = []
    for i, ov in enumerate(tl.get("overlay_events") or [], 1):
        if not isinstance(ov, dict) or not ov.get("path"):
            bad.append(f"第 {i} 层没有 path（要盖哪段素材？）")
            continue
        if ov.get("start") is None or ov.get("end") is None:
            if ov.get("segments"):
                bad.append(f"第 {i} 层锚了 segments（{ov['segments']}）却没算出盖在哪几秒——"
                           "锚点解析这一步没跑到，先确认 asr 产物在这个会话里存在")
            else:
                bad.append(f"第 {i} 层既没锚到 asr 段落（segments），也没写 start/end——"
                           "这一层不知道该盖在哪几秒")
            continue
        if float(ov["end"]) > total + 0.05:
            bad.append(f"第 {i} 层盖到 {float(ov['end']):.2f} 秒，超出成片总长 {total:.2f} 秒")
    return bad


async def _check_overlay_media(tl: dict[str, Any]) -> None:
    """渲染前把每个覆盖层**探一遍**，画不出来的直接指名道姓报错。

    为什么不沿用「丢字幕不丢成片」那条静默兜底：少一层盖层，用户看到的画面和计划卡
    说好的不一样，而成片照样返回成功——这种错**只有画面本身知道**，界面、产物、
    回执上全看不出来。先探一次（一个盖层一次 ffprobe）就能把它变成报错。
    """
    bad = _overlay_window_issues(tl)
    for i, ov in enumerate(tl.get("overlay_events") or [], 1):
        path = str((ov or {}).get("path") or "") if isinstance(ov, dict) else ""
        if not path or ov.get("start") is None:
            continue      # 已在 _overlay_window_issues 里报过，别再探一个没定的层
        try:
            info = await asyncio.to_thread(mediaops.probe, path)
        except MediaError as e:
            bad.append(f"第 {i} 层（{Path(path).name}）取不到画面：{e}")
            continue
        clip_dur = float(info.get("duration") or 0.0)
        s0 = float(ov.get("src_start") or 0.0)
        s1 = float(ov.get("src_end") or (s0 + max(0.2, float(ov["end"]) - float(ov["start"]))))
        if s1 > clip_dur + 0.05:
            bad.append(f"第 {i} 层要取源片 {s0:.2f}~{s1:.2f} 秒，而这个素材只有 "
                       f"{clip_dur:.2f} 秒（改小 src_end，或换一段更长的素材）")
    if bad:
        raise ValueError("覆盖层有画不出来的，先改掉再渲：\n"
                         + "\n".join(f"  · {b}" for b in bad))


def _close_clips(handles: list) -> None:
    """关掉每一个 MoviePy 文件 clip。

    每一个都握着一个 ffmpeg 子进程和打开的文件：漏关一个，Windows 上就把整份
    工作区目录锁到进程结束——失败清理和 sweep_stale 都删不掉它，「工作区随时
    可弃」成了空话。关不掉只可能是成片已经没了的事，所以这里不往上抛。
    """
    for c in handles:
        try:
            c.close()
        except Exception:
            pass


def _overlay_layers(tl: dict[str, Any], size: tuple[int, int], handles: list) -> list:
    """覆盖层（overlay_events）→ 画面层：盖在主轨之上，**永远不带声音**。

    为什么不带声音：覆盖层的用途是「讲到这句时换成风景镜头，口播继续」——
    盖层自带音轨就会和口播抢同一个声床，正是用户报的「音声不变」被破坏。

    与字幕那条兜底口径**不同**：这里丢层等于用户的指令没执行，而且「层没出来」
    在成片里只是一帧颜色不对，没有任何现场能反推。所以逐层收集原因后 raise——
    真机上 MoviePy 2.x 的 VideoFileClip 没有 .width（只有 .w），那个
    AttributeError 被静默 continue 吞掉过，排查时只剩「绿色没盖上」一句话。
    """
    from moviepy import VideoFileClip
    from moviepy.video.fx import Crop

    w, h = size
    layers = []
    bad: list[str] = []
    for i, ov in enumerate(tl.get("overlay_events") or [], 1):
        try:
            if not isinstance(ov, dict) or not ov.get("path"):
                bad.append(f"第 {i} 层没有 path")
                continue
            s0 = float(ov.get("src_start") or 0.0)
            s1 = float(ov.get("src_end") or (s0 + 2.0))
            src = VideoFileClip(ov["path"], audio=False)
            handles.append(src)
            s1 = min(s1, float(src.duration))
            if s1 - s0 < 0.05:
                bad.append(f"第 {i} 层取源片 {s0:.2f}~{s1:.2f} 秒，实际长度为 0"
                           f"（素材只有 {float(src.duration):.2f} 秒，改小 src_start）")
                continue
            clip = src.subclipped(s0, s1)
            # 盖层最多盖到窗口结束：源片比窗口长就截尾（不拉时长，拉时长会变速）
            window = max(0.2, float(ov["end"]) - float(ov["start"]))
            if float(clip.duration) > window:
                clip = clip.subclipped(0, window)
            sw, sh = float(src.w), float(src.h)
            contain = str(ov.get("fit") or "cover") == "contain"
            k = min(w / sw, h / sh) if contain else max(w / sw, h / sh)
            clip = clip.resized((max(1, int(round(sw * k))), max(1, int(round(sh * k)))))
            if not contain:
                clip = clip.with_effects([Crop(x_center=int(clip.w) // 2,
                                               y_center=int(clip.h) // 2,
                                               width=w, height=h)])
            layers.append(clip.with_start(float(ov["start"]))
                          .with_position("center"))
        except Exception as exc:
            bad.append(f"第 {i} 层（{Path(ov.get('path') or '?').name}，盖在 "
                       f"{ov.get('start')}~{ov.get('end')} 秒）画不出来：{type(exc).__name__}: {exc}")
    if bad:
        raise ValueError("覆盖层有画不出来的，先改掉再渲：\n"
                         + "\n".join(f"  · {b}" for b in bad))
    return layers


def _render_with_moviepy(tl: dict[str, Any], dst: Path, settings: Settings,
                         notify) -> None:
    """MoviePy 2.x 渲染：多轨合成 + 字幕 + 配音 + BGM（阻塞，to_thread 内跑）。"""
    from moviepy import (AudioFileClip, CompositeAudioClip, CompositeVideoClip,
                         VideoFileClip)
    from moviepy.video.fx import FadeIn, FadeOut

    _patch_moviepy_subclip()

    w, h, fps = tl["width"] or 1280, tl["height"] or 720, max(1.0, tl["fps"] or 25.0)
    duration = tl["duration"] or 0.1
    notify("video_track", 10)
    # 能关掉 reader 的只有刚构造出来的那个文件 clip：subclipped / resized / with_effects
    # 返回的都是共享同一 reader 的浅拷贝，而 CompositeAudioClip.close() 是空操作。
    handles: list = []
    layers = []
    styles = tl.get("transition_styles") or []
    for i, ev in enumerate(tl["events"]):
        # audio=False：音轨统一由 audio_events 提供，别顺手为源视频再开一个无人关闭的
        # 音频 reader（with_audio(None) 丢掉的正是它，Windows 上锁的就是它）
        vc = VideoFileClip(ev["path"], audio=False)
        handles.append(vc)
        vc = vc.subclipped(float(ev["src_start"]), float(ev["src_end"]))
        vc = vc.resized((w, h)).with_start(ev["start"])
        style = ev.get("fade_style")
        if style is None:
            style = "fade" if ev.get("kind") == "transition" else (
                styles[i] if i < len(styles) else None)
        if style in ("fade", "fadeblack", "dissolve"):
            vc = vc.with_effects([FadeIn(0.25), FadeOut(0.25)])
        layers.append(vc.with_position("center"))
    composed = CompositeVideoClip(layers, size=(w, h))
    duration = min(float(duration), composed.duration)
    notify("subtitles", 40)
    sub_layers = _subtitle_layers(tl, (w, h), settings)
    if tl.get("overlay_events"):
        try:
            ov_layers = _overlay_layers(tl, (w, h), handles)
        except ValueError:
            # raise 发生在 write_videofile 的 finally 之前：此刻已开的主轨和盖层
            # clip 一个都没关，Windows 上就把整份工作区目录锁到进程结束。
            _close_clips(handles)
            raise
    else:
        ov_layers = []
    # 字幕与画面层**拍平在同一层**合成，而不是套一层 CompositeVideoClip。
    #
    # 为什么：MoviePy 2.x 的 compose_on 在背景带 alpha 时，每层每帧都要新建整幅
    # RGBA 画布再做 paste + alpha_composite（moviepy/video/VideoClip.py:781-793），
    # 而且内层合成的 mask 每帧重算（compositing/CompositeVideoClip.py:130-139）。
    # 套两层就等于把整幅画面的合成做两遍——渲染时间基本与「层数×画布面积」成正比，
    # 而真机实测渲染 660s 占整跑 69%，是本链路最大的单点。
    #
    # 拍平不改变结果：字幕层本来就带 with_start/with_position，它作为兄弟层与
    # 「先合成画面、再把它和字幕合成」在数学上等价。已逐帧验证：
    # .runtime/audit/verify_p1_flatten.py 对真实素材 75/75 帧像素 sha1 完全一致，
    # 耗时 40.7 → 24.4 ms/帧（1.67×）。
    canvas = (CompositeVideoClip([*layers, *ov_layers, *sub_layers], size=(w, h))
              if (sub_layers or ov_layers) else composed)
    canvas = canvas.subclipped(0, duration)
    notify("audio", 55)
    audio_items = []
    for ae in tl.get("audio_events", []):
        try:
            ac = AudioFileClip(ae["path"])
            handles.append(ac)
            # 原声混剪：音轨来自源视频的口播区间（src_start/src_end）
            if ae.get("src_start") is not None and ae.get("src_end") is not None:
                ac = ac.subclipped(float(ae["src_start"]), float(ae["src_end"]))
            ac = ac.with_start(ae["start"])
            # 逐段音量：选区改里拧的那一格（0~2 倍，见 timeline_edit.EDITABLE）。
            # 只有显式给了且不等于 1.0 才挂效果器——给没拧过的段挂一个 volume=1
            # 会重排出不同的浮点字节，把「没改就不该重烧」那条缓存口径破掉。
            vol = ae.get("volume")
            if vol is not None and abs(float(vol) - 1.0) > 1e-3:
                from moviepy.audio.fx import MultiplyVolume
                ac = ac.with_effects([MultiplyVolume(float(vol))])
            audio_items.append(ac)
        except Exception:
            continue
    bgm = tl.get("bgm")
    if bgm and Path(bgm["path"]).exists():
        try:
            from moviepy.audio.fx import AudioLoop, MultiplyVolume
            # AudioLoop 内部 concatenate 出 CompositeAudioClip，而它的 close() 是空操作：
            # 必须留住下面这个原始 clip，否则整条 BGM 的 wav 句柄没人能关。
            looped = AudioFileClip(bgm["path"])
            handles.append(looped)
            # ``offset_sec`` 只有按窗口渲染时才写：这一段要播的是「整片第 off 秒起的
            # 那一截配乐」。缺省 0 = 从头播，与整片渲染的行为逐字节一致。
            off = float(bgm.get("offset_sec") or 0.0)
            src_len = float(looped.duration or 0.0)
            phase = off % src_len if src_len > 0 else 0.0
            bc = looped.with_effects([AudioLoop(duration=phase + duration)])
            if phase > 0:
                bc = bc.subclipped(phase, phase + duration)
            bc = bc.with_effects([MultiplyVolume(bgm.get("volume", 0.2))])
            audio_items.append(bc)
        except Exception:
            pass
    if audio_items:
        mixed = CompositeAudioClip(audio_items)
        # 配音整段挂在分组起点，裁短画面后音轨可能比画面长：不夹住，mux 就把尾巴续上去
        if float(mixed.duration or 0) > duration:
            mixed = mixed.subclipped(0, duration)
        canvas = canvas.with_audio(mixed)
    notify("encoding", 70)
    try:
        canvas.write_videofile(str(dst), fps=fps, codec="libx264", audio_codec="aac",
                               preset="ultrafast", threads=8,
                               logger=_encode_logger(notify),
                               temp_audiofile=str(dst.with_name("temp_audio.m4a")))
    finally:
        _close_clips(handles)



def _render_segmented(tl: dict[str, Any], dst: Path, settings: Settings,
                      notify) -> None:
    """分段渲染：按 60 秒切时间线，每段用 MoviePy 渲染再拼接。

    ``notify`` 每段都要报一次：不报的话整条路径在看门狗眼里「从未有过进度」，
    长片必然被判死（真机现场就是这一条把正在跑的渲染打死、再开第二份）。
    """
    say = notify or (lambda *_: None)
    total = float(tl.get("duration", 0))
    seg_dur = 60.0
    n_segs = max(1, int(total // seg_dur) + (1 if total % seg_dur > 0 else 0))
    tmp = _attempt_dir(dst, "seg")
    parts = []
    for i in range(n_segs):
        s, e = i * seg_dur, min(total, (i + 1) * seg_dur)
        if e - s < 0.5:
            continue
        seg_tl = _slice_timeline(tl, s, e)
        if not seg_tl.get("events"):
            continue
        part = tmp / f"{i:03d}.mp4"
        try:
            _render_with_moviepy(seg_tl, part, settings, notify)
        except Exception:
            _render_via_ffmpeg(seg_tl, part, notify)
        # 分段路径的进度按「已完成段数」推进（60 → 95），末段拼接再补一次。
        say("segments", 60 + int(35 * (i + 1) / max(1, n_segs)))
        if part.exists() and part.stat().st_size > 0:
            parts.append(part)
    if not parts:
        raise MediaError("分段渲染：所有段都失败")
    list_file = tmp / "_list.txt"
    write_concat_list(list_file, parts)
    mediaops.ffmpeg("-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(dst))


def _slice_window(tl: dict[str, Any], start: float, end: float) -> dict[str, Any]:
    """时间线 → 只覆盖 ``[start, end)`` 这一窗口的**可独立渲染**副本（渲染期已本地化的路径）。

    与老的 ``_slice_timeline`` 的差别只有一处，但那一处是致命的：配音段（``audio_events``
    只有 ``path/start/duration``，没有源区间）跨过窗口边界时，旧写法把整段原样带进
    两个窗口，于是**同一段配音在每个窗口里都从第一个字重播**。整片渲染看不见这个 bug
    （只有一个窗口），按窗口切片渲染会把它变成「一句话讲两遍」。所以这里按窗口边界
    显式算出源区间（``src_start/src_end``），``_render_with_moviepy`` 就只取该取的那一截。

    配乐同理：每一段吃进去的是「这一窗口在整片时间里对应的那一截配乐」，用
    ``bgm.offset_sec`` 表达（见 ``_render_with_moviepy``）。于是拼接出来的配乐是连续的，
    而换配乐也如实进了缓存键。
    """
    def _clip(items: Any, *, audio: bool = False) -> list[dict[str, Any]]:
        out = []
        for ev in items or []:
            if not isinstance(ev, Mapping) or ev.get("start") is None:
                continue
            s = round(float(ev.get("start") or 0.0), 3)
            e = (round(float(ev["end"]), 3) if ev.get("end") is not None else
                 round(s + float(ev.get("duration") or 0.0), 3))
            if e <= start or s >= end:
                continue
            ns, ne = max(s, start), min(e, end)
            shift = ns - s
            cut = {**ev, "start": round(ns - start, 3), "end": round(ne - start, 3)}
            if ev.get("src_start") is not None:
                cut["src_start"] = round(float(ev["src_start"]) + shift, 3)
                if ev.get("src_end") is not None:
                    cut["src_end"] = round(float(ev["src_end"]) + (ne - e), 3)
                elif ev.get("src_end") is None and ev.get("src_start") is not None:
                    cut["src_end"] = round(float(cut["src_start"]) + (ne - ns), 3)
            elif audio:
                # 没写源区间 = 「整文件从 start 播」：切片必须自己长出源区间
                cut["src_start"] = round(shift, 3)
                cut["src_end"] = round(shift + (ne - ns), 3)
            if audio or "duration" in ev:
                cut["duration"] = round(ne - ns, 3)
            out.append(cut)
        return out

    sliced = {
        "width": tl.get("width", 1280), "height": tl.get("height", 720),
        "fps": tl.get("fps", 25.0), "duration": round(end - start, 3),
        "events": _clip(tl.get("events")),
        "audio_events": _clip(tl.get("audio_events"), audio=True),
        "subtitles": _clip(tl.get("subtitles")),
        "bgm": tl.get("bgm"), "transition_styles": [],
        "mode": tl.get("mode", ""),
    }
    # 转场样式原本按**整片**下标取（``transition_styles[i]``），切片之后下标全变了：
    # 这里把它落进每一段自己身上（``fade_style``），渲染端按段读，窗口内外才一致。
    styles = tl.get("transition_styles") or []
    for i, ev in enumerate(tl.get("events") or []):
        style = _fade_style_at(tl, styles, i)
        for cut in sliced["events"]:
            if cut.get("id") == ev.get("id") and style:
                cut["fade_style"] = style
    if tl.get("overlay_events"):
        sliced["overlay_events"] = _clip(tl["overlay_events"])
    if sliced["bgm"]:
        sliced["bgm"] = {**sliced["bgm"], "offset_sec": round(start, 3)}
    return sliced


#: 老名字继续可用（分段渲染兜底路径与既有引用都在叫它）
_slice_timeline = _slice_window


def _fade_style_at(tl: Mapping[str, Any], styles: Any, i: int) -> str | None:
    """第 i 段的转场样式：与 ``_render_with_moviepy`` **同一判据**，两处不能各写一份。"""
    if str((tl.get("events") or [])[i].get("kind") or "") == "transition":
        return "fade"
    return styles[i] if styles and i < len(styles) else None


def _fade_index_map(tl: Mapping[str, Any]) -> dict[int, str]:
    styles = tl.get("transition_styles") or []
    return {i: _fade_style_at(tl, styles, i) or ""
            for i in range(len(tl.get("events") or []))}


def _fade_style_by_id(tl: Mapping[str, Any]) -> dict[str, str]:
    """窗口 id → 这一窗实际吃的转场样式（前端只认段 id，不认 events 的下标）。"""
    by_id: dict[str, str] = {}
    for i, ev in enumerate(tl.get("events") or []):
        sid = str((ev or {}).get("id") or "")
        style = _fade_style_at(tl, tl.get("transition_styles") or [], i)
        if sid and style:
            by_id[sid] = style
    return by_id


class SegmentSliceCache:
    """按窗口的切片缓存：``render-windows/{会话}/{窗口键}/{clip.mp4,meta.json}``。

    为什么键里带会话而不做全局共享：内容哈希相同的两段确实能复用，但对象键里带会话
    才谈得上「这是谁的画面字节」——全局前缀等于把一条片子的帧交给任何算得出哈希的人。
    复用真正发生的场景本来就在会话内：同一人同一对话里的重跑、以及选区改只重烧受影响段。

    与图形科普片那条链的差别：那边一镜的像素是**浏览器逐帧截图**烧出来的（贵到必须缓存），
    这边一段是从源片里剪出来的（MoviePy 一次合成）。缓存的价值不在省像素，而在
    **让「只重烧受影响段」成为可核对的事实**。

    读失败一律当未命中（重烧一遍即可），写失败由调用方记进 ``degraded``——
    缓存坏了不该让出片失败。
    """

    FILES = ("clip.mp4", "meta.json")
    _TYPES = {"clip.mp4": "video/mp4", "meta.json": "application/json"}

    def __init__(self, workspace: Any, session_id: str) -> None:
        self.ws = workspace
        self.sess = session_id

    def obj_key(self, key: str, name: str) -> str:
        return f"render-windows/{_safe(self.sess)}/{key}/{name}"

    async def fetch(self, key: str, dst_dir: Path) -> dict[str, Path] | None:
        try:
            if await self.ws.objects.head(self.obj_key(key, "meta.json")) is None:
                return None
        except Exception:                        # noqa: BLE001 - 探测失败当未命中
            return None
        dst_dir.mkdir(parents=True, exist_ok=True)
        out: dict[str, Path] = {}
        for name in self.FILES:
            try:
                data = b"".join([c async for c in self.ws.objects.get_stream(
                    self.obj_key(key, name))])
            except Exception:                    # noqa: BLE001 - 缺一个文件即整体未命中
                return None
            if not data:
                return None
            (dst_dir / name).write_bytes(data)
            out[name] = dst_dir / name
        return out

    async def store(self, key: str, src: dict[str, Path]) -> None:
        for name in self.FILES:
            p = src.get(name)
            if p is None or not Path(p).exists():
                raise FileNotFoundError(f"缓存缺文件：{name}")
            await self.ws.publish(str(p), self.obj_key(key, name),
                                  content_type=self._TYPES[name])


#: 一次最多给多少个窗口抽代表帧（每帧一次 ffmpeg，几十秒的片子也就几十张）。
MAX_SEGMENT_FRAMES = 200


def _window_frames(tl: Mapping[str, Any], film: Path, sids: list[str],
                   dst_dir: Path) -> tuple[dict[str, Path], list[str]]:
    """从**渲好的成片**里按窗口取代表帧 → ({窗口 id: PNG}, 降级说明)。

    为什么从成片抽而不是从缓存切片抽：成片里这一刻是「画面 + 字幕 + 覆盖层」叠完的
    结果，编辑器的缩略图要给用户看的正是这个合成结果；而缓存切片是叠字幕**之前**的
    一段，拿它当缩略图会让「你看到的」和「你点到的」对不上。
    """
    say = []
    out: dict[str, Path] = {}
    marks = te.window_boundaries(tl)
    by_id = {te.window_id_at(tl, s): (s, e) for s, e in marks}
    picked = [sid for sid in sids if sid in by_id][:MAX_SEGMENT_FRAMES]
    if len(sids) > MAX_SEGMENT_FRAMES:
        say.append(f"代表帧只取了前 {MAX_SEGMENT_FRAMES} 个窗口"
                   f"（共 {len(sids)} 个），后面的行没有缩略图")
    dst_dir.mkdir(parents=True, exist_ok=True)
    for sid in picked:
        s, e = by_id[sid]
        mid = round(s + (e - s) / 2, 3)
        try:
            out[sid] = mediaops.extract_frame(film, mid, dst_dir / f"{_safe(sid)}.png")
        except Exception as exc:  # noqa: BLE001 - 缺一张缩略图不该牵连整条片子
            say.append(f"{sid}：代表帧没抽出来（{type(exc).__name__}: {str(exc)[:120]}）")
    return out, say


#: 窗口切片的编码口径。口径（分辨率/帧率/采样率/声道/封装参数）一变，让旧键整体
#: 失效——旧字节不会报错，只会在拼接处给出对不上的时间戳。
WINDOW_CLIP_FMT = "avc-aac44100st-1"


def _canon_window(src: Path, dst: Path, *, fps: float | None, width: int,
                  height: int, duration: float) -> Path:
    """把一窗的字节改写成**全片统一口径**：同分辨率、同帧率、44.1k 立体声，并且**必有音轨**。

    为什么每窗都要过这一道：末段拼接用的是 concat 解复用器 + ``-c copy``（只搬字节，
    不再编码一次），它要求每一段的编码参数一致；而三级取材的来源天生不齐——MoviePy
    刚烧的切片跟着源片走声道与采样率，上一版成片切出来的是那一片当时的参数，缓存里
    还可能躺着更早的一份。参数不齐时 ``-c copy`` 要么直接报错，要么在接缝处花屏。

    补静音轨是为了「一定对得上」而不是「大概有声音」：无声窗在渲染里是合法的（覆盖层
    段、纯音乐段），缺音轨的那一段会让整条拼接失败。
    """
    has_audio = bool(mediaops.probe(src).get("has_audio"))
    args: list[str] = ["-i", str(src)]
    if not has_audio:
        args += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                 "-t", f"{max(0.04, float(duration)):.3f}"]
    args += ["-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0",
             "-vf", f"scale={width}:{height}" + (f",fps={fps:g}" if fps else ""),
             "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-ar", "44100", "-ac", "2"]
    if fps:
        args += ["-r", f"{fps:g}", "-vsync", "cfr"]
    # mp4 的时间刻度也要一致：concat 复制流时按每份文件自己的 timescale 重算 PTS，
    # 两份 timescale 不同（MoviePy 与 ffmpeg 默认就不一样）接缝处就会漂移零点几秒。
    args += ["-video_track_timescale", "30000", str(dst)]
    mediaops.ffmpeg(*args, timeout=1800)
    return dst


def _cache_hit_is_our_format(got: dict[str, Path] | None) -> bool:
    """缓存命中 → 这份切片是不是当前口径；不是就当没命中（重烧一次，覆盖同一个键）。"""
    if not got:
        return False
    try:
        meta = json.loads((got.get("meta.json") or Path("_")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return meta.get("fmt") == WINDOW_CLIP_FMT


async def render_windowed(tl: dict[str, Any], dst: Path, settings: Settings,
                          notify, *, canonical: Mapping[str, Any],
                          cache: SegmentSliceCache | None = None,
                          base_film: Path | None = None,
                          rebuild_ids: set[str] | None = None,
                          base_doc: Mapping[str, Any] | None = None,
                          work: Path) -> dict[str, Any]:
    """按窗口渲染：命中的复用、未受影响的从上一版成片里切、只有改过的才重烧。

    三级取材，顺序就是代价顺序：
    ① 窗口缓存命中（这条会话以前烧过这一窗口）；
    ② 上一版成片的对应窗口**没被改动**，就直接从成片里切那几秒——省下的正是
       「第一次选区改」那一趟：以前整片只能重渲，未受影响的段不必再吃一遍源片；
    ③ 都没有才用 MoviePy 从源片重烧这一段。

    ②为什么成立：本链的补丁合同**不改总长**（见 timeline_edit 的模块说明），窗口边界
    与上一版逐秒对齐，未改动的窗口在旧成片里就是它自己。一旦总长变了（重排、删段），
    这个前提就不成立，调用方不该传 ``base_film``。

    ②为什么还需要 ``rebuild_ids`` 才敢用：「缓存没命中」不等于「这一窗没改」——恰恰
    相反，改过的窗口正是没命中的那些。旧片里那一窗烙的是**改之前**的字幕和画面，
    切过来会把用户的改动原样抹掉，而且那份错字节还会被钉进缓存、从此每次命中都错。
    所以点名要重烧的窗口一律跳过②，直接回源片重烧；不传（只有整片出片那一路）就
    保守当作「全都得重烧」——宁可慢，不出错片。

    不论来自哪一级，每一窗的字节最后都要过 :func:`_canon_window` 统一编码口径，
    于是末段拼接只是搬字节（``-c copy``）而不是把整片再编码一遍——省的就是这一份。
    缓存里存的也是统一之后的切片，所以命中的窗口不必再补一次转码。

    ``cache_key`` 全部按**规范化时间线**（对象键，不是本机路径）算：本机路径每次尝试
    都可能不同，拿它算键就等于每次都不命中。
    """
    say = notify or (lambda *_: None)
    work.mkdir(parents=True, exist_ok=True)
    wins = te.windows(canonical, fade=_fade_index_map(canonical))
    marks = te.window_boundaries(tl)
    if len(wins) != len(marks):
        raise ValueError(
            f"按窗口渲染：规范化时间线有 {len(wins)} 个窗口而渲染用的时间线有 "
            f"{len(marks)} 个——两份时间线不是同一版，缓存与成片会错开")
    must_rebuild = ({w[0] for w in wins} if rebuild_ids is None
                    else set(rebuild_ids))
    if base_doc is not None:
        # 补一遍点名：调用方那份 rebuild_ids 是按**改前那张表**的窗口名字算的，而本函数
        # 之前还有两道会换名字的动作（音画校准改段的内容、段 id 按内容重打）。名字一漂，
        # 那一窗就从点名清单上消失，于是它被当成「没改」直接从旧片切——真机踩过：拧了第一窗
        # 的取源区间（画面段 id 就是按素材+取源区间算的，改它必改名），音画校准又把压在它
        # 底下的画面段钉到新位置，那一窗的名字从 ev-52cea4bed2 变成 ev-12c33fa9e5；同一次还
        # 拧了音量（音量只进缓存键、不改名，但那一窗没进名单就连音量也没重烧）。结果用户改的
        # 字幕、拧的音量原样没进新片，那份旧字节还被钉进切片缓存冒充新输入（此后每次命中都错）。
        # 所以这里按**秒区间**对齐两份时间线，逐窗比输入清单：区间对不上或输入不同就算改过。
        prev_inputs = {(round(w[1], 3), round(w[2], 3)): w[3] for w in
                       te.windows(base_doc, fade=_fade_index_map(base_doc))}
        must_rebuild |= {sid for sid, s, e, inputs, _k in wins
                         if inputs != prev_inputs.get((round(s, 3), round(e, 3)))}
    degraded: list[str] = []
    ledger: list[dict[str, Any]] = []
    parts: list[Path] = []
    total = max(1, len(wins))
    fps = float(tl.get("fps") or 0) or None
    cw, ch = int(tl.get("width") or 1280), int(tl.get("height") or 720)
    for n, (sid, s, e, _inputs, key) in enumerate(wins):
        sec = round(e - s, 3)
        win_dir = work / f"win{n:03d}"          # 每窗自己的目录：命中项绝不互相覆盖
        win_dir.mkdir(parents=True, exist_ok=True)
        clip = win_dir / "clip.mp4"             # 统一口径后的那一份（进缓存、进拼接）
        whence = "rendered"
        if cache is not None and _cache_hit_is_our_format(
                await cache.fetch(key, win_dir)):
            clip, whence = win_dir / "clip.mp4", "cached"
        if (whence == "rendered" and base_film is not None
                and sid not in must_rebuild and Path(base_film).is_file()):
            try:
                await asyncio.to_thread(
                    mediaops.ffmpeg, "-ss", f"{s:.3f}", "-i", str(base_film),
                    "-t", f"{sec:.3f}", str(win_dir / "raw.mp4"), timeout=1800)
                await asyncio.to_thread(_canon_window, win_dir / "raw.mp4", clip,
                                        fps=fps, width=cw, height=ch, duration=sec)
                whence = "base_cut"
            except Exception as exc:  # noqa: BLE001 - 切不动就重烧，别把这次渲染押在旧片上
                degraded.append(f"{sid}：没能从上一版成片里切出来"
                                f"（{type(exc).__name__}: {str(exc)[:120]}），改用源片重烧")
        if whence == "rendered":
            seg = _slice_window(tl, s, e)
            if not seg.get("events"):
                degraded.append(f"{sid}：这一窗口（{s}~{e}s）排不出画面段，跳过")
                ledger.append({"id": sid, "sec": sec, "cache_key": key,
                               "cached": False, "skipped": True})
                say("segments", int(90 * (n + 1) / total))
                continue
            await asyncio.to_thread(
                _render_with_moviepy, seg, win_dir / "raw.mp4", settings,
                lambda stage, pct: say("segments",
                                       int(90 * (n + (pct or 0) / 100) / total)))
            await asyncio.to_thread(_canon_window, win_dir / "raw.mp4", clip,
                                    fps=fps, width=cw, height=ch, duration=sec)
        if whence != "cached" and cache is not None:
            # 新烧出来的、以及从上一版成片切出来的窗口都钉进缓存：第二次选区改
            # 既不必重烧，也不必再读旧片——缓存从此自足。
            (win_dir / "meta.json").write_text(
                json.dumps({"id": sid, "sec": sec, "cache_key": key,
                            "from": whence, "fmt": WINDOW_CLIP_FMT},
                           ensure_ascii=False), encoding="utf-8")
            try:
                await cache.store(key, {"clip.mp4": clip, "meta.json": win_dir / "meta.json"})
            except Exception as exc:  # noqa: BLE001 - 存不进只让下次多烧一次
                degraded.append(f"{sid}：切片没进缓存（{type(exc).__name__}: "
                                f"{str(exc)[:120]}），下次这一窗口还要重烧")
        parts.append(clip)
        ledger.append({"id": sid, "sec": sec, "cache_key": key,
                       "cached": whence in ("cached", "base_cut"), "from": whence})
        say("segments", int(90 * (n + 1) / total))
    if not parts:
        raise MediaError("按窗口渲染：一个窗口都没排出来")
    list_file = work / "_wlist.txt"
    write_concat_list(list_file, parts)
    try:
        await asyncio.to_thread(
            mediaops.ffmpeg, "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", str(dst), timeout=1800)
    except Exception as exc:  # noqa: BLE001 - 参数不齐就重编码拼一次，慢但稳
        degraded.append(f"窗口拼接用了重编码兜底（{type(exc).__name__}: "
                        f"{str(exc)[:120]}）")
        await asyncio.to_thread(mediaops.concat, parts, dst, fps=fps)
    say("concat", 96)
    # planned_rebuild 是**渲染器自己认定应当重烧**的窗口名单（含 base_doc 按秒区间补点名
    # 的那几个），与 rebuilt/reused/ledger 同一套 canonical 名字。局部改的账据此核对，而不
    # 拿调用方改前那张表的名字（expected）来比——那套名字可能已被校准/重打 id 换掉。
    return {"ledger": ledger, "degraded": degraded,
            "planned_rebuild": [r["id"] for r in ledger if r["id"] in must_rebuild],
            # 跳过的窗**不算重烧**：它压根没画面，既没烧也没复用。混进 rebuilt 会让
            # 局部改那条「真烧的窗 ⊆ 应当重烧的窗」判据假红（报成缓存键漏算输入），
            # 而真实原因只是「这一窗排不出画面段」——那份账另有 degraded 与 skipped 记。
            "rebuilt": [r["id"] for r in ledger
                        if not r.get("cached") and not r.get("skipped")],
            "reused": [r["id"] for r in ledger if r.get("cached")],
            "skipped": [r["id"] for r in ledger if r.get("skipped")],
            "windows": len(ledger)}


class PatchVideoNode(RenderVideoNode):
    """口播/素材片的「选区改」后端：按命中表给的指针改几格，只重烧受影响的窗口。

    为什么继承出片节点而不是另写一条渲染路：局部改的全部价值在于**它走的是同一条
    流水线**——同一套闸门（覆盖层锚点、音画同步硬闸、对象键存在性、抽帧证据）、同一种
    产物形状、同一个按窗口切片缓存。另写一条必然出现「局部改出来的这一版少了某道校验」
    这种漂移，而漂移只有抽帧才看得见，那时像素已经烧完。

    真正的差异只有三处，全在这一层：
    * **读哪一版时间线**：不读会话里的 ``plan_timeline*``（它可能已被后来的规划覆盖），
      读那一版成片**自己带的编辑包**——命中表里嵌着它所量的那一版时间线与指纹；
    * **落在哪个产物号**：分叉成一个新作用域，旧版的成片/表/代表帧一个字节都不动，
      所以「改坏了回去」不需要重渲，直接播旧版；
    * **多出来的那份账**：改了哪几段、按输入比对**应当**重烧哪几窗、**实际**重烧了哪几窗、
      旧版成片还在不在原位。
    """

    name = "patch_video"
    display_name = "口播片局部改"
    description = (
        "改一版**已经出过片**的口播/素材片，不重新规划也不整片重渲：edits 按命中表给的指针"
        "改某几格——字幕文案与样式、某段画面取源片的哪一截、盖层素材与它的窗口、某段配音"
        "换成哪条声音。只有受影响的那几个窗口重新烧像素，其余窗口直接复用上一版字节，"
        "产出一条**新版本**（新 artifact_id），旧版原样留着可以对比或直接回去。"
        "必须带 base_artifact_id（上一版返回体顶层的 artifact_id），且它自带的命中表指纹"
        "要与所改的那版时间线一致；不一致就是「拿着旧表改新片」，会被拒收，"
        "此时唯一出路是重新出片（顺带重新量表）。"
        "**本工具不改总长也不改顺序**：段与口播句子的对应是这条链的基准，重排、删段、"
        "改段长都会把画面挪到别的口播句子底下，那是重新规划（plan_timeline* → render_video），"
        "不是选区改。改完照样过出片前的每一道闸（音画同步、对象键、覆盖层窗口）。"
        "渲染是分钟级：返回 status=queued/running 时须继续调 render_status"
        "（同 artifact_id）直到 done/failed")
    # 没有 DAG 上游：要改的东西全在 base_artifact_id 指向的那一版里，而 required_nodes
    # 一旦写了 render_video，补齐依赖时会**重跑一次整片出片**。
    required_nodes: list[str] = []
    require_explicit_call = True
    #: 同 ``MotionPatchBase``：本节点会在体里分叉出新产物作用域，MCP 入口必须把渲染任务行
    #: 开在那个新号上，而不是调用方传来的 ``_default``（那正是 base 那一版的账）。
    forks_artifact_scope = True
    ephemeral = ("media_url",)
    input_schema = _obj("口播/素材片局部改（只重烧受影响的窗口）", {
        "base_artifact_id": {
            "type": "string",
            "description": "要改的那一版成片的产物号（render_video 或 patch_video 返回体顶层的"
                           " artifact_id）。这一版必须带命中表——没有表就不知道屏幕上这一块"
                           "对回时间线的哪一段",
        },
        "edits": {
            "type": "array",
            "description": "逐格改值。每条 {pointer, value[, segment_id]}：pointer **必须原样"
                           "取自命中表条目的 field**（形如 /subtitles/7/text、/events/2/src_end、"
                           "/audio_events/1/volume、/bgm/volume），不自己拼字段名；"
                           "value 是这一格的新值；segment_id 建议带上该条目的段号"
                           "（带了指针与段号不符就整批拒收，防止拿旧表改新片）。"
                           "能改的：字幕文字与样式（style/color/font_size/position）、"
                           "某段画面或声音取源片的哪一截（src_start/src_end，成对生效、"
                           "输出长度不变）、某段声音的音量（volume，0~2 倍）、配乐整条的"
                           "音量与起播偏移（/bgm/volume、/bgm/offset_sec）、盖层素材与它的窗口。"
                           "用户亲手拧过声音或取景的那几段会被标成「按用户手改」，"
                           "渲染前的自动校准与音画同步闸从此不管它们（改动静默被钉回去才是 bug）。"
                           "只认白名单里的字段：改段长、改顺序、删段都不在本工具范围内",
            "items": {"type": "object",
                      "properties": {
                          "pointer": {"type": "string"},
                          "value": {"description": "这一格的新值（数字字段传数字或数字串；"
                                                   "path 传素材的 obj: 引用或对象键）"},
                          "segment_id": {"type": "string"}},
                      "required": ["pointer", "value"]},
        },
        "wait_sec": {
            "type": "number",
            "description": "本次调用内联等待的秒数（缺省用 [capabilities].render_grace_sec，"
                           "上限 render_wait_max_sec）。传 0 表示只提交不等",
        },
    }, required=["base_artifact_id"])

    async def process(self, state, inputs):
        sess = state.session_id
        base = str(inputs.get("base_artifact_id") or "").strip()
        if not base:
            # 与代码镜那条同一条口径：挡住之后要指出下一步，否则模型会去别处乱试。
            raise ValueError(
                "局部改：必须指定 base_artifact_id——要改的是哪一版成片"
                "（render_video 返回体顶层的 artifact_id）。如果还没出过片，就没有可改的"
                "基准：要改脚本就先改 plan_timeline，再调 render_video 出片")

        bundle = await self._bundle(sess, base)
        doc, whence, fp = await self._base_timeline(sess, base, bundle)
        patched, report = te.plan_patch(doc, edits=inputs.get("edits") or ())
        # 改完照样按内容重打段 id：改了 src 区间的画面段、改了字的字幕段都会拿到**新 id**，
        # 于是新命中表里的指针指向的确实是这一版，而旧 id 不会冒充还在。
        assign_segment_ids(patched)
        expected = te.expected_rebuild_ids(
            doc, patched, fade=_fade_index_map(doc), new_fade=_fade_index_map(patched))
        artifact = await self._fork(state, sess=sess, base=base, doc=patched)
        film = await self._base_film(state, sess, base)

        jobs = self.storage.render_jobs
        # 出片那条链已经开了这一版（新作用域）的任务行，失败也由它写 failed 行；
        # 这里只把补丁账叠到终态之后，让轮询端与刷新重放拿到的就是本次返回的那份事实。
        out = await super().process(
            state, {"timeline": patched, "render_mode": "segments",
                    "wait_sec": inputs.get("wait_sec")},
            base_film=film, rebuild_ids=set(expected), base_doc=doc)

        before, base_video, extra, base_shot = await self._ledger(
            sess, base, report, out, whence=whence, fp=fp, expected=expected,
            base_doc=doc)
        out["evidence"][0:0] = extra
        out["patch"] = {"base_artifact_id": base, "doc_fingerprint": fp,
                        "doc_source": whence, "expected_rebuild": expected,
                        "before_frames": before, "before_frame_shots": base_shot,
                        "base_video": base_video,
                        **report}
        await jobs.succeed(sess, artifact, out["video"], float(out["duration"]),
                           result=out, attempt=None)
        return out

    # ---- 那一版成片自己带的编辑包 ----

    async def _bundle(self, sess: str, base: str) -> dict[str, Any]:
        """读 base 那一版的命中表包（段与字段 + 它所量的时间线 + 指纹）。

        读不到表就拒这次局部改，而不是退化成「按字段名猜」：命中表是屏幕上这一块与
        时间线那一段之间唯一的凭据，没有它时指针就只能由调用方编，而编错的指针会改到
        另一个字段上——**改错了地方还不报错**是这条链最贵的失败模式。
        """
        key = f"renders/{_safe(sess)}/{_safe(base)}/hitmap.json"
        try:
            if await self.storage.objects.head(key) is None:
                raise ValueError(
                    f"局部改：{base} 这一版没有命中表（{key} 读不到：出片时没量到，"
                    "或产物已过期）。没有表就不知道屏幕上这一块对应时间线的哪一段，"
                    "指针只能靠猜——请重新出片（render_video 会顺带重新量表）")
            raw = b"".join([c async for c in self.storage.objects.get_stream(key)])
            bundle = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读不出来与读不到是同一件事
            raise ValueError(
                f"局部改：{base} 的命中表读不成（{type(exc).__name__}: "
                f"{str(exc)[:160]}）——请重新出片") from exc
        if not isinstance(bundle, dict):
            raise ValueError(f"局部改：{base} 的命中表不是一个对象")
        return bundle

    async def _base_timeline(self, sess: str, base: str,
                             bundle: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """→ (那一版渲的时间线, 从哪儿读到的, 指纹)。

        只认编辑包自带的 ``doc``：会话里的 ``plan_timeline`` 会被后来的规划覆盖，拿它
        冒充旧版就是拿新时间线去配旧命中表，指针落下去改的就是别的段。所以指纹比不上
        就直接拒，没有「退到会话产物再试一下」这一路。
        """
        fp = str(bundle.get("doc_fingerprint") or "")
        embedded = bundle.get("doc")
        if not (isinstance(embedded, Mapping) and embedded):
            raise ValueError(
                f"局部改：{base} 的命中表里没有嵌时间线（那是量表时用的旧版格式或写坏了）。"
                "重新出片（render_video）会按当前时间线重新量一份带底稿的表")
        doc = dict(embedded)
        got_fp = te.fingerprint(doc)
        if not fp or fp != got_fp:
            raise ValueError(
                f"局部改：{base} 的命中表量的是另一版时间线（表指纹 {fp or '没有'}、"
                f"表里那份底稿的指纹 {got_fp}）——中间时间线被改过，指针会把新版的段认错。"
                "重新出片（render_video，会按当前时间线重新量表）是唯一出路")
        return doc, "这一版成片自带的编辑包（命中表里的 doc）", fp

    async def _base_film(self, state: NodeState, sess: str, base: str) -> Path | None:
        """把上一版成片取到本机；取不到就回 None（那只是这次不能借旧字节省一趟重烧）。"""
        row = await self.storage.render_jobs.get(sess, base)
        key = str((row or {}).get("video_object_key") or "")
        if not key:
            return None
        try:
            return await self.storage.workspace.localize_ref(
                f"obj:{key}", self._work(state, "render", "base"))
        except Exception:  # noqa: BLE001 - 旧字节取不回，segments 路径自会逐窗重烧
            return None

    # ---- 换一份产物作用域 ----

    async def _fork(self, state: NodeState, *, sess: str, base: str,
                    doc: dict[str, Any]) -> str:
        """分叉出新产物作用域并把改动同步成「会话当前时间线」；→ 新产物号。

        为什么必须换作用域：渲染任务行、成片字节、命中表、代表帧全都按 artifact_id 落位，
        沿用 base 的号等于把旧版覆盖掉——那样「改坏了回去」只能重渲一次。

        为什么同时把改动写回当前作用域的 ``plan_timeline*``：那一份是**模型**下一次调
        render_video 时读的。不写，就会出现「用户已经局部改过三处，而模型换配乐重渲时
        把三处改动全丢了」——那是把用户的编辑当草稿。旧版片子自己不受影响：它的底稿
        存在自己那份编辑包里。
        """
        artifact = state.artifact_id or ""
        if artifact in ("", "_default") or artifact == base:
            # 等于 base 的那一种必须换号：沿用就是把旧版覆盖掉，而旧版留着才能
            # 「改坏了直接播回去」——那一版片子是这次局部改唯一的退路。
            artifact = new_patch_scope_id()
        repo = self.storage.artifacts(sess, artifact)
        try:
            await repo.clone_from(self.storage.artifacts(
                sess, base if base and base != "_default" else "_default"))
        except Exception as exc:  # noqa: BLE001 - 带不上上游不影响本次出片，如实记一笔
            state.summary.notes.append(
                f"局部改：上游产物没带进新作用域 {artifact}"
                f"（{type(exc).__name__}: {str(exc)[:120]}）——本次照常出片，"
                "后续若要接着这一版跑别的节点，可能要重跑那些上游")
        hint = ("这一版局部改已入库：继续改请带**本次返回的 artifact_id** 再调 patch_video；"
                "要加段、删段、改顺序或改段长，请重走 plan_timeline* → render_video")
        for scope in (artifact, ""):
            target = self.storage.artifacts(sess, scope)
            written = False
            for key, field in (("plan_timeline_ai_transition", "timeline_ai"),
                               ("plan_timeline_pro", "timeline_pro"),
                               ("plan_timeline", "timeline")):
                payload = await target.get(key)
                if isinstance(payload, Mapping) and payload.get(field) is not None:
                    await target.put(key, {**payload, field: doc, "next_hint": hint})
                    written = True
            if not written:
                await target.put("plan_timeline", {"timeline": doc, "next_hint": hint})
        state.artifact_id = artifact
        state.store = await ArtifactStore.open(repo, sess, artifact)
        return artifact

    # ---- 那份多出来的账 ----

    async def _ledger(self, sess: str, base: str, report: dict[str, Any],
                      out: dict[str, Any], *, whence: str, fp: str,
                      expected: list[str],
                      base_doc: Mapping[str, Any] | None = None
                      ) -> tuple[dict[str, str], str, list[dict[str, Any]],
                                 dict[str, str]]:
        """改前的代表帧 + 旧成片是否还在 + 三条局部改专属证据（插在通用证据前面）。

        第四个返回值是「这一版的新窗口名 → base 那一版的旧窗口名」：取帧口只认
        ``(artifact_id, shot)`` 去拼对象键，而改过的窗口在新版里换了名字，前端拿新名配
        base 去取就整块取空——那份映射得由算得出它的人（这里）发出去。
        """
        # 对比帧按**要重烧的那几窗**取，不按被点名的段 id：改了字幕，用户要比的是
        # 「这一窗的画面跟着变了没有」，而出片时留的帧是按窗口（画面段 id）抽的——
        # 拿 su-*/ov-* 去取只会次次取空，那条「改前长什么样」的账就此形同虚设。
        #
        # 取哪几窗用**渲染器自己算出的 planned_rebuild**，不取调用方改前那份名字点名的
        # expected：渲染前还有音画校准与重打段 id 两道，改过的窗口可能因此换个名字（真机
        # 踩过 ev-52cea4bed2 → ev-12c33fa9e5），expected 用的是改前那套名字，与 rebuilt
        # （渲染器台账，也是校准后的名字）不是同一套，拿来比会误判。planned_rebuild 与
        # rebuilt 同源同名才可比，也正是从旧片取对比帧的那几窗。取不到时退回 expected。
        planned = ([x for x in (out.get("segment_cache") or {}).get("planned_rebuild") or []
                    if x]
                   or [x for x in expected if x])
        want = planned
        # 窗口名在渲染前会被校准/重打段 id 改掉（见 assign_segment_ids）：改过的窗口从 base
        # 的 ev-X 漂成 patched 的 ev-Y，而 base 的代表帧是按**旧名**存的——拿 planned 里的
        # 新名直接去 base 取会整块取空，前端「改前/改后」摆的改前那一帧就此消失（真机踩过：
        # 改了第一窗音量，before_frames 全空，对比区只剩改后）。但补丁合同不改画面段的
        # start/end（见 timeline_edit.EDITABLE：events 没有 start/end），两代窗口的**边界与
        # 顺序逐一对齐**：于是按渲染台账顺序把新名映射回 base 同位置的旧名去取帧，键仍用新名
        # ——前端按窗口 id 对齐改前/改后，读的还是漂移后的这一套名字，只是字节取自 base 那一版。
        ledger_ids = [str(r.get("id")) for r in
                      ((out.get("segment_cache") or {}).get("ledger") or [])
                      if r.get("id")]
        base_sids = ([sid for sid, _s, _e, _i, _k in te.windows(base_doc)]
                     if base_doc is not None else [])
        frame_of = dict(zip(ledger_ids, base_sids)) if len(ledger_ids) == len(base_sids) else {}
        before: dict[str, str] = {}
        base_shot: dict[str, str] = {}
        for sid in want:
            base_sid = frame_of.get(sid, sid)
            key = f"renders/{_safe(sess)}/{_safe(base)}/frames/{_safe(base_sid)}.png"
            try:
                if await self.storage.objects.head(key) is not None:
                    before[sid] = key
                    base_shot[sid] = base_sid
            except Exception:  # noqa: BLE001 - 对比帧读不到只说明帧没留住，不说明改动没发生
                continue

        base_row = await self.storage.render_jobs.get(sess, base)
        base_video = str((base_row or {}).get("video_object_key") or "")
        still_there = False
        if base_video:
            try:
                still_there = await self.storage.objects.head(base_video) is not None
            except Exception:  # noqa: BLE001
                still_there = False

        if not want:
            before_note = "本次没有一格内容变化，所以没有对比帧"
        else:
            missing = sorted(set(want) - set(before))
            before_note = (f"要重烧的 {len(want)} 窗在旧片里的代表帧取到了 {len(before)}"
                           + (f"，缺 {missing}（base 那一版没留住这些窗的帧）" if missing else ""))

        cache = out.get("segment_cache") or {}
        rebuilt = [str(x) for x in (cache.get("rebuilt") or [])]
        reused = [str(x) for x in (cache.get("reused") or [])]
        # 判据是「应当重烧的窗」= 逐窗比对输入清单算出来的那一份（与渲染器算缓存键用的是
        # 同一个函数）。窗口 id 与被点名的段 id 不同一套名字：改一句字幕要重烧的是它压在
        # 的那个**画面窗口**，所以这里比的是窗口，不是 changed_ids。
        extra = [
            _ev(f"局部改读的是「这一版片子自己的底稿」（{whence}，指纹 {fp}），"
                "不是会话里可能被后来规划覆盖过的那一份",
                "machine", verified=True,
                proof="命中表包里的 doc 与 doc_fingerprint 由同一份字节写出，"
                      "落笔前又按表里的 doc 复算了一遍指纹"),
            _ev(f"只重烧受影响窗口：点名 {len(report['changed_ids'])} 段，"
                f"按输入比对应当重烧 {len(planned)} 窗（{'、'.join(planned) or '没有'}），"
                f"这次真烧的是 {len(rebuilt)} 窗（{'、'.join(rebuilt) or '没有'}），"
                f"其余 {len(reused)} 窗直接复用已有字节",
                "machine", verified=set(rebuilt) <= set(planned),
                proof="窗口缓存键 = 这一窗真正吃进去的全部输入（画面段 + 压在它时间区间里的"
                      "字幕/声音/盖层 + 配乐相位 + 转场，见 timeline_edit.window_inputs），"
                      "没被改动的窗口逐字相同，于是整窗跳过"
                if set(rebuilt) <= set(planned) else
                f"没改动的窗口里有 {sorted(set(rebuilt) - set(planned))} 被重烧了——"
                "缓存键漏算了某个影响画面的输入，或把不该算的算进去了",
            ),
            _ev(f"旧版本没有被覆盖：{base} 的成片"
                + ("仍在原位" if still_there else "字节已不在")
                + f"（{base_video or '没有记录对象键'}）；{before_note}",
                "machine", verified=still_there,
                proof="新版本落在分叉出来的新作用域，写的是另一组对象键"
                if still_there else "旧版成片不在了：回不去旧版，只能重渲"),
        ]
        return before, base_video, extra, base_shot


def _attempt_dir(dst: Path, tag: str) -> Path:
    """给兜底渲染的中转目录一个**每次尝试都不同**的名字。

    原先用的是 ``_fb_{stem}`` / ``_seg_{stem}`` 这种固定名。一旦同一产物被重渲
    （看门狗判死后的重试、或两次提交撞在一起），两份渲染会写进同一个目录：
    现场就留下过 69 个分段时间戳分两波、互相覆盖的痕迹，成片可能是两次尝试的混合体。
    加上 pid 与时间戳后，两次尝试各写各的，最后成片仍是同一个 dst（后者覆盖前者，
    符合「同产物重渲覆盖同一个成片键」的既有语义）。
    """
    import os
    import time as _time

    stamp = f"{os.getpid()}-{int(_time.time() * 1000) % 1000000}"
    d = Path(dst).with_suffix("").parent / f"_{tag}_{Path(dst).stem}_{stamp}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _render_via_ffmpeg(tl: dict[str, Any], dst: Path, notify=None) -> None:
    """兜底渲染：画面切片拼接（无原声）+ audio_events/BGM 混音。

    MoviePy 失败时的保底路径。与 ``_render_with_moviepy`` 对齐：
    画面轨不带原声（``-an``），音轨统一由 ``audio_events`` + BGM 提供。

    ``notify(stage, percent)`` 必须**全程**被调用，不能只在开头报一次：渲染停滞看门狗
    按「多久没进度」判死，一次都不报的表等于「立刻停滞」——真机上这就表现为
    「正常在跑的渲染被判失败，然后重试又开第二份」。每个切片报一次，进度就有节奏了。
    """
    say = notify or (lambda *_: None)
    tmp = _attempt_dir(dst, "fb")

    # 1. 画面：切片（无音频）→ concat
    parts = []
    n_ev = max(1, len(tl["events"]))
    for i, ev in enumerate(tl["events"]):
        part = tmp / f"{i:03d}.mp4"
        dur = max(0.04, float(ev["src_end"]) - float(ev["src_start"]))
        mediaops.ffmpeg("-ss", f"{float(ev['src_start']):.3f}", "-i", str(ev["path"]),
                        "-t", f"{dur:.3f}", "-an",
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(part))
        parts.append(part)
        say("video_track", 60 + int(20 * (i + 1) / n_ev))
    list_file = tmp / "_vlist.txt"
    write_concat_list(list_file, parts)
    video_only = tmp / "_video.mp4"
    mediaops.ffmpeg("-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(video_only))

    # 1b. 覆盖层：盖在主轨之上，**不带声音**（声音仍全部来自 audio_events/BGM）。
    overlays = [o for o in (tl.get("overlay_events") or [])
                if isinstance(o, dict) and o.get("path")
                and o.get("start") is not None and o.get("end") is not None]
    if overlays:
        w, h = int(tl.get("width") or 1280), int(tl.get("height") or 720)
        base = video_only
        video_only = tmp / "_video_ov.mp4"
        args = ["-i", str(base)]
        for k, o in enumerate(overlays):
            s0 = float(o.get("src_start") or 0.0)
            olen = max(0.04, float(o["end"]) - float(o["start"]))
            args += ["-ss", f"{s0:.3f}", "-t", f"{olen:.3f}", "-i", str(o["path"])]
        chain, prev = [], "[0:v]"
        for k, o in enumerate(overlays):
            s, e = float(o["start"]), float(o["end"])
            ratio = ("increase" if str(o.get("fit") or "cover") != "contain" else "decrease")
            fit_part = (f"scale={w}:{h}:force_original_aspect_ratio={ratio}"
                        + (f",crop={w}:{h}" if ratio == "increase" else ""))
            chain.append(f"[{k + 1}:v]{fit_part},setpts=PTS-STARTPTS+{s:.3f}/TB[f{k}]")
            mid = f"[m{k}]"
            chain.append(f"{prev}[f{k}]overlay=x=(W-w)/2:y=(H-h)/2:eof_action=pass"
                         f":enable='between(t,{s:.3f},{e:.3f})'{mid}")
            prev = mid
        args += ["-filter_complex", ";".join(chain), "-map", prev, "-an",
                 "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                 str(video_only)]
        mediaops.ffmpeg(*args)
        say("video_track", 80)
    say("audio", 82)

    # 2. 抽取 audio_events 各段音频
    audio_segs: list[tuple[Path, float]] = []
    for j, ae in enumerate(tl.get("audio_events", [])):
        seg = tmp / f"_a{j}.wav"
        ss = float(ae.get("src_start", 0.0))
        # 取「结束点」必须按 src_end → end → src_start+duration 的次序回退。
        # ``_build_timeline`` 写出的 audio_events **只有 path/start/group_id**，
        # 没有 src_end 也没有 end——原先只回退到 ``end``（默认 0.0），于是
        # 「配音 6.0s」被算成 ``max(0.04, 0 - 0)`` = 0.04s，抽出来的是一段 0.04s 的
        # 静音。整条 ffmpeg 兜底路径因此**始终出无声片**，而且不报错、看不出问题。
        if "src_end" in ae:
            se = float(ae["src_end"])
        elif "end" in ae:
            se = float(ae["end"])
        else:
            se = ss + float(ae.get("duration", 0.0) or 0.0)
        dur = max(0.04, se - ss)
        # 逐段音量与 MoviePy 那条路同一口径（见 _render_with_moviepy）：兜底路径
        # 不读它，就会出现「MoviePy 一崩，用户拧的音量静默失效而没人知道」。
        vol = ae.get("volume")
        af = (["-af", f"volume={float(vol):.3f}"]
              if vol is not None and abs(float(vol) - 1.0) > 1e-3 else [])
        try:
            mediaops.ffmpeg("-ss", f"{ss:.3f}", "-i", str(ae["path"]),
                            "-t", f"{dur:.3f}", "-vn", "-ac", "2", "-ar", "48000",
                            *af, "-c:a", "pcm_s16le", str(seg))
            audio_segs.append((seg, float(ae.get("start", 0.0))))
        except Exception:
            continue
    say("audio", 88)

    # 3. BGM（循环到总时长 + 调音量）
    bgm = tl.get("bgm")
    bgm_wav: Path | None = None
    if bgm and Path(bgm["path"]).exists():
        bgm_wav = tmp / "_bgm.wav"
        vol = float(bgm.get("volume", 0.2))
        total = float(tl.get("duration", 0)) or 9999
        try:
            mediaops.ffmpeg("-stream_loop", "-1", "-i", str(bgm["path"]),
                            "-t", f"{total:.3f}",
                            "-af", f"volume={vol}",
                            "-ac", "2", "-ar", "48000",
                            "-c:a", "pcm_s16le", str(bgm_wav))
        except Exception:
            bgm_wav = None

    # 4. 混音 + mux
    if not audio_segs and not bgm_wav:
        mediaops.ffmpeg("-i", str(video_only),
                        "-f", "lavfi", "-i", "anullsrc=cl=stereo:r=48000",
                        "-c:v", "copy", "-c:a", "aac", "-shortest", str(dst))
        say("encoding", 96)
        return

    inputs = ["-i", str(video_only)]
    filter_parts: list[str] = []
    idx = 0
    for seg_path, start_t in audio_segs:
        inputs += ["-i", str(seg_path)]
        idx += 1
        delay_ms = max(0, int(start_t * 1000))
        filter_parts.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms}[a{idx}]")
    if bgm_wav:
        inputs += ["-i", str(bgm_wav)]
        idx += 1
        filter_parts.append(f"[{idx}:a]adelay=0|0[a{idx}]")
    mix_labels = "".join(f"[a{i}]" for i in range(1, idx + 1))
    mix_filter = f"{mix_labels}amix=inputs={idx}:duration=longest"
    filter_complex = ";".join(filter_parts) + (
        f";{mix_filter}:normalize=0[aout]")
    try:
        mediaops.ffmpeg(*inputs,
                        "-filter_complex", filter_complex,
                        "-map", "0:v", "-map", "[aout]",
                        "-c:v", "copy", "-c:a", "aac",
                        "-shortest", str(dst))
    except Exception as exc:
        # ffmpeg < 5.1 has no amix.normalize. Its default divides every input
        # by the input count; volume=N restores the same loudness as normalize=0.
        if "normalize" not in str(exc) or "not found" not in str(exc):
            raise
        legacy_filter = ";".join(filter_parts) + (
            f";{mix_filter},volume={idx}[aout]")
        mediaops.ffmpeg(*inputs,
                        "-filter_complex", legacy_filter,
                        "-map", "0:v", "-map", "[aout]",
                        "-c:v", "copy", "-c:a", "aac",
                        "-shortest", str(dst))
    say("encoding", 96)


def _find_font(preferred: str, font_dirs: list[str]) -> Path:
    names = (preferred, "msyh", "msyhbd", "simhei", "NotoSansCJK-Regular", "arial")
    dirs = [Path(d) for d in font_dirs]
    for d in dirs:
        for name in names:
            for ext in (".ttf", ".ttc", ".otf"):
                f = d / f"{name}{ext}"
                if f.exists():
                    return f
    # Debian 系（含本镜像的 fonts-noto-cjk）把字体装在 /usr/share/fonts/<类型>/<厂商>/
    # 两层之下，font_dirs 填的 /usr/share/fonts 顶层一个字体文件都没有——只扫顶层就会
    # 一路落到根本不存在的 "arial"，TextClip 抛错被上层 except 吞掉，整条字幕静默消失。
    for d in dirs:
        for name in names:
            for ext in (".ttf", ".ttc", ".otf"):
                got = next(iter(sorted(d.rglob(f"{name}{ext}"))), None)
                if got:
                    return got
    for d in dirs:            # 目录里没有偏好字体：退到该目录下任意 ttf/ttc
        got = next(iter(sorted(p for ext in (".ttf", ".ttc", ".otf")
                               for p in d.rglob(f"*{ext}"))), None)
        if got:
            return got
    return Path("arial")


REAL_NODE_CLASSES = [
    # 输入阶段 → 素材处理层 → 逻辑与脚本层 → 时间轴规划层 → 最终输出
    SearchMediaNode, LoadMediaNode,
    SplitShotsNode, UnderstandClipsNode, FilterClipsNode, GroupClipsNode,
    AsrNode, CorrectTranscriptNode, SpeechRoughCutNode,
    ScriptTemplateRecNode, GenerateScriptNode, GenerateAITransitionNode,
    TransitionRecNode, TextRecNode, GenerateVoiceoverNode, SelectBGMNode,
    PlanTimelineNode, PlanTimelineProNode, PlanTimelineAITransitionNode,
    RenderVideoNode, PatchVideoNode,
]


#: 设计 §22 的 18 项基线（**工具名**口径，映射见文档附录 D）。
#: `NODE_PROFILE=design_baseline` 时只暴露这些，用于「严格对齐设计」的验收；
#: 产品档不受它约束。**不含 `plan_timeline`**——设计清单里没有它（设计自身矛盾，
#: 见文档 X6），但产品档必须保留，否则设计自己的 WORKFLOW SKILL 走不通。
DESIGN_BASELINE_NODES = [
    "load_media", "search_media", "split_shots", "asr", "speech_rough_cut",
    "generate_ai_transition", "understand_clips", "filter_clips", "group_clips",
    "generate_script", "script_template_rec", "generate_voiceover", "select_BGM",
    "transition_rec", "text_rec", "plan_timeline_pro",
    "plan_timeline_ai_transition", "render_video",
]


def build_real_registry(settings: Settings, providers: Providers, storage: Storage,
                        allowed: list[str] | None = None) -> NodeRegistry:
    """实例化真实节点；allowed 为 TOML available_nodes 白名单。"""
    # 网页出片节点延迟到这里导入：它的模块反过来引本模块的 StoryNode/_obj/_JobProgress，
    # 模块级互相导入会因加载顺序炸掉其中一边。
    #
    # 2026-10-25：`plan_motion` / `render_motion_code` / `patch_motion_code` 三个节点
    # **连同它们那一万行的图形科普链一起删了**（`motion/` 下 11 个模块 + `nodes/` 下 3 个）。
    # 之前只是把它们从白名单里摘掉——那时文件还在、注册表还 import 它们，
    # 于是"关掉"只是"模型看不见"，代码一天不删就得跟着每个改动一起维护。
    # 要找回某一版：`git show 71616c7:backend/open_storyline/motion/shot_writer.py`。
    from .web_nodes import RenderWebNode
    # 简洁视频线：三个原子节点（2026-10-27 取代黑盒 simple_film）。
    from .simple_nodes import (PlanShortFilmNode, RenderShortFilmNode,
                               WriteShortShotsNode)
    reg = NodeRegistry()
    # 节点档位（R16）：design_baseline = 严格按设计的 18 项（验收用）；product = 产品全量。
    # 显式传入的 allowed（TOML 白名单）优先，档位只在没给白名单时兜底。
    if allowed is None and os.getenv("NODE_PROFILE", "product") == "design_baseline":
        allowed = list(DESIGN_BASELINE_NODES)
    name_to_cls = {cls.name: cls for cls in [
        *REAL_NODE_CLASSES, RenderWebNode,
        PlanShortFilmNode, WriteShortShotsNode, RenderShortFilmNode]}
    # 白名单两种写法都收（2026-10-27，R19）：
    #   工具名 `load_media`（产品 TOML 的写法）与类名 `LoadMediaNode`（设计稿的写法）。
    # 设计稿的 available_nodes 写的是类名，直接拿类名去查 name_to_cls 会一个都
    # 注册不上，而且 `keep_only` 会把扫包进来的全裁掉——**工具面上什么都剩不下**。
    clsname_to_cls = {cls.__name__: cls for cls in name_to_cls.values()}

    node_cfg = NodeConfig(settings, providers, storage)

    def _factory(cls: type) -> Any:
        # 文档写法：`NodeClass(cfg)`（R20）。加依赖时只改 NodeConfig，
        # 不用动每个节点的构造调用点。
        return cls(node_cfg, registry=reg)

    # 先按 TOML 的 available_node_pkgs 扫包（设计 §22 register 的第一步）。
    # 产品档把该键补进两份 TOML 后，这条路径才真正生效；没配 = 跳过，行为不变。
    for pkg in (getattr(settings, "available_node_pkgs", None) or []):
        reg.scan_package(pkg, _factory)

    for nm in (allowed or list(name_to_cls)):
        if nm in reg:
            continue                      # 扫包已经注册过（同一个类，不重复实例化）
        cls = name_to_cls.get(nm) or clsname_to_cls.get(nm)
        if cls is not None:
            _factory(cls)

    # 白名单是**最终**权威：扫包会把整包节点都拉进来，这里按白名单裁掉其余。
    # 先把类名换成工具名再裁，否则写类名的白名单会把所有节点裁光。
    reg.keep_only([clsname_to_cls[c].name if c in clsname_to_cls and c not in name_to_cls
                   else c for c in (allowed or [])] or None)
    return reg
