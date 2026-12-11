# -*- coding: utf-8 -*-
"""短视频工具链的**装配**测试：六个工具装得上、参数对、工程能往返、B 链真的摘了。

不调模型、不渲染。功能由 `tools/smoke_tools_e2e.py` 真机跑（约 6 次调用）。

    python tests/test_short_video.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.tool import ToolRegistry  # noqa: E402
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.tools.short_video import (  # noqa: E402
    MIN_SEC, MAX_SEC, ListShortFilmsTool, ReadShortFilmTool, _clamp_seconds,
    _make_film_contract_errors, _normalize_scene_input, register_short_video_tools)
from open_storyline.simple import edit, film, kernel, project  # noqa: E402

_CHECKS = 0
_FAILS = 0


def check(cond: bool, label: str) -> None:
    global _CHECKS, _FAILS
    _CHECKS += 1
    if cond:
        print(f"  ok   {label}")
    else:
        _FAILS += 1
        print(f"  XX   {label}")


def main() -> int:
    print("\n① 原生工具：装得上、名字与参数对")
    # 2026-10-27：`plan_short_film` 与 `render_short_film` 改成了 MCP 节点
    # （`nodes/simple_nodes.py`），原生侧不再注册——同名两套实现会互相盖。
    # 这里只验剩下四个原生工具。
    reg = ToolRegistry()
    register_short_video_tools(reg, storage=None)
    normalized, normalize_error = _normalize_scene_input({
        "scenes": [
            {"start": 0, "end": 3, "description": "慢动作拳击沙袋"},
            {"start": 3, "end": 6, "description": "拳手剪影转身"},
        ],
    }, prompt="搏击理论", seconds=6)
    check(not normalize_error and normalized and normalized["total_sec"] == 6,
          "嵌套 scenes 自动归一化并保留总时长")
    check(normalized and [s["text"] for s in normalized["shots"]]
          == ["慢动作拳击沙袋", "拳手剪影转身"],
          "嵌套 description 正确映射为字幕/TTS 文本")
    normalized_strings, string_shot_error = _normalize_scene_input({
        "shots": [
            "{'sec': 3.0, 'text': '一镜'}",
            "{'sec': 3.5, 'text': '二镜'}",
        ],
    }, prompt="字符串分镜", seconds=None)
    check(not string_shot_error and normalized_strings
          and normalized_strings["total_sec"] == 6.5,
          "模型把镜头写成字符串对象时仍能安全归一化并累计总时长")
    _bad_scenes, bad_scene_error = _normalize_scene_input({
        "scenes": [{"start": 0, "end": 3, "description": ""}],
    }, prompt="坏分镜", seconds=3)
    check(bool(bad_scene_error), "空描述分镜在渲染前结构化拒绝")
    check(reg.tool_names == ["make_short_video", "reshoot_shot",
                             "export_film_project", "set_film_bgm",
                             "voice_short_film", "read_short_film",
                             "list_short_films"],
          f"注册表里正好这七个（{reg.tool_names}）")
    defs = {d["function"]["name"]: d["function"] for d in reg.get_definitions()}
    check(set(defs["make_short_video"]["parameters"]["properties"])
          == {"prompt", "seconds", "aspect", "style", "render", "voice",
              "captions", "bgm", "scenes"},
          "make_short_video 的参数含 captions 与 scenes")
    check(defs["make_short_video"]["parameters"]["required"] == ["prompt"],
          "只有 prompt 必填（其余都有缺省，模型不必猜）")
    check(set(defs["reshoot_shot"]["parameters"]["properties"])
          == {"film_id", "shot", "note"},
          "reshoot_shot 的参数是 film_id/shot/note")
    check(defs["reshoot_shot"]["parameters"]["required"] == ["film_id", "shot"],
          "note 不必填（用户没说改什么时也要能改）")
    check(defs["list_short_films"]["parameters"]["properties"] == {},
          "list_short_films 无参数")
    check(defs["read_short_film"]["parameters"]["required"] == ["film_id"],
          "read_short_film 必须给准确 film_id")
    check(defs["voice_short_film"]["parameters"]["required"] == ["film_id"],
          "voice_short_film 按已有工程加旁白")
    check(set(defs["set_film_bgm"]["parameters"]["properties"])
          == {"film_id", "bgm", "start_sec", "play_sec", "preserve_voice"},
          "set_film_bgm 可指定音频、截取起点、时长并保留已有旁白")

    print("\n② 工具属性：只读的那件能并发，会写的那两件不能")
    check(reg.get("list_short_films").read_only, "list_short_films 声明只读")
    check(reg.get("list_short_films").concurrency_safe, "只读 → 可与别的调用同批")
    check(reg.get("read_short_film").read_only
          and reg.get("read_short_film").concurrency_safe,
          "read_short_film 只读，可与片单/检索同批")
    check(not reg.get("voice_short_film").read_only,
          "voice_short_film 会写新音轨/成片，不伪装成只读")
    for name in ("make_short_video", "reshoot_shot", "set_film_bgm"):
        t = reg.get(name)
        check(not t.read_only and not t.concurrency_safe,
              f"{name} 会写状态且未声明读写集 → 独占一批")

    print("\n③ 描述里必须有的路由话术（这是模型不重做整片的唯一依据）")
    mk = defs["make_short_video"]["description"]
    rs = defs["reshoot_shot"]["description"]
    check("不需要用户上传任何素材" in mk, "make_short_video 说清「零素材」")
    check("reshoot_shot" in mk and "不要重新调这个工具" in mk,
          "make_short_video 主动把改镜指向 reshoot_shot")
    check("不要用 make_short_video 重做整条" in rs,
          "reshoot_shot 明确禁止「重做整条」")
    check("原样" in rs, "note 要求填用户原话（不翻译成术语）")
    check("read_short_film" in defs["list_short_films"]["description"]
          and "read_node_history" in defs["list_short_films"]["description"],
          "片单明确指向 read_short_film，并禁止用 read_node_history 读历史工程")
    voice_desc = defs["voice_short_film"]["description"]
    check("画面不重渲染" in voice_desc and "write_short_shots" in voice_desc,
          "已有片配音明确走音轨替换，禁止重做分镜")
    bgm_desc = defs["set_film_bgm"]["description"]
    check("画面不重渲染" in bgm_desc and "只要音乐" in bgm_desc,
          "★ 纯 BGM 有独立工具路由，不再拿配音工具冒充")

    print("\n④ 秒数夹紧：3~240，非法值退回 30")
    check(_clamp_seconds(12) == 12 and _clamp_seconds(30) == 30, "正常值原样")
    check(_clamp_seconds(5) == 5, "★ 用户要 5 秒就保留 5 秒，不偷偷抬到 8 秒")
    check(_clamp_seconds(2) == MIN_SEC, f"太短抬到 {MIN_SEC}")
    check(_clamp_seconds(999) == MAX_SEC, f"太长压到 {MAX_SEC}（内核物理上限）")
    check(_clamp_seconds("胡说") == 30 and _clamp_seconds(None) == 30, "非法值退回 30")

    print("\n⑤ 工程往返：存 → 读 → 改 → 列，且每镜单独落一份")
    tmp = Path(tempfile.mkdtemp(prefix="film-proj-"))
    real_out = kernel.out_dir
    kernel.out_dir = lambda: tmp          # type: ignore[assignment]
    # `film.safe_scene`（动效那套兜底）随旧路径一起删了；叙事兜底还在，
    # 而且它才是现在唯一的兜底，用它造一个合法的 body 来跑工程往返。
    from open_storyline.simple.scene import safe_story_scene
    body = safe_story_scene({"text": "测试字幕"}, index=0) + \
        "\nconst _caption = '测试字幕';"
    try:
        code, tl = film.assemble([body, body], [3.0, 3.0], ["slide"])
        fid = project.new_id()
        project.save(fid, code=code, prompt="冒烟", seconds=6.0, aspect="portrait",
                     fps=30, plan={"title": "冒烟片", "shots": [
                         {"text": "测试字幕"}, {"text": "测试字幕"}]},
                     secs=[3.0, 3.0], kinds=["slide"], bodies=[body, body],
                     audit={}, coverage={}, calls=2,
                     owner_user_id="u-a", conversation_id="c-a",
                     version_id="ver-1", version_hash="hash-1")
        doc = project.load(fid)
        check(doc["bodies"] == [body, body], "bodies 原样读回（改一镜靠它）")
        check(doc["kinds"] == ["slide"] and doc["secs"] == [3.0, 3.0],
              "转场与每镜秒数也读得回")
        check((project.dir_of(fid) / "film.tsx").read_text(encoding="utf-8") == code,
              "film.tsx 与拼装结果逐字一致（重渲直接用这一份）")
        check((project.dir_of(fid) / "s01.tsx").exists()
              and (project.dir_of(fid) / "s02.tsx").exists(),
              "每镜单独一份 s01.tsx / s02.tsx（人能直接读改）")
        check(doc.get("subtitles") == [
            {"shot": 1, "text": "测试字幕", "sec": 3.0},
            {"shot": 2, "text": "测试字幕", "sec": 3.0},
        ], "工程保存时固化逐镜字幕副本，不依赖未来分镜内部结构")
        project.update(fid, mp4_url="http://x/y.mp4")
        check(project.load(fid)["mp4_url"] == "http://x/y.mp4", "update 只改指定字段")
        read_back = json.loads(asyncio.run(ReadShortFilmTool().execute(fid)))
        check(read_back["ok"] and [x["text"] for x in read_back["shot_texts"]]
              == ["测试字幕", "测试字幕"],
              "read_short_film 按工程读取逐镜字幕，不依赖当前 run 的 Store")
        check(not read_back["unverified_in_code"],
              "读取字幕时同时校验文字确实存在于 film.tsx")
        rows = project.list_recent()
        check(rows and rows[0]["id"] == fid and rows[0]["shots"] == 2,
              f"list_recent 能看到（{rows[0]['id'] if rows else '空'}）")
        check("bodies" not in (rows[0] if rows else {}),
              "list_recent 不读 bodies（列表要快）")
        check(project.main_film_id("u-a", "c-a") == fid,
              "one conversation resolves to one stable main film id")
        check(project.list_recent(user_id="u-b") == [],
              "another user cannot discover the film in list_recent")
        try:
            project.load(fid, user_id="u-b")
            foreign_blocked = False
        except PermissionError:
            foreign_blocked = True
        check(foreign_blocked, "another user cannot load the film by id")
        with use_identity("u-b", "c-b"):
            listed_for_b = json.loads(asyncio.run(
                ListShortFilmsTool().execute()))
            read_for_b = json.loads(asyncio.run(
                ReadShortFilmTool().execute(fid)))
        check(listed_for_b.get("films") == [],
              "list_short_films is scoped to the current user")
        check(read_for_b.get("ok") is False,
              "read_short_film rejects another user's film id")
        project.save(
            fid, code=code, prompt="冒烟 v2", seconds=6.0, aspect="portrait",
            fps=30, plan={"title": "冒烟片 v2", "shots": [
                {"text": "测试字幕"}, {"text": "测试字幕"}]},
            secs=[3.0, 3.0], kinds=["slide"], bodies=[body, body],
            audit={}, coverage={}, calls=2,
            owner_user_id="u-a", conversation_id="c-a",
            version_id="ver-2", version_hash="hash-2")
        v2 = project.load(fid, user_id="u-a")
        snapshots = list((project.dir_of(fid) / "versions").glob("v0001-*"))
        check(v2["version"] == 2 and v2["version_id"] == "ver-2"
              and bool(snapshots),
              "creative resave creates a recoverable FilmVersion snapshot")

        print("\n⑥ 改一镜的入参校验在调模型之前")
        try:
            asyncio.run(edit.reshoot(doc, 9, note="x"))
            check(False, "镜号越界没有拦下")
        except kernel.KernelError as exc:
            check("镜号要在 1~2" in str(exc), f"越界在调模型前被拦：{str(exc)[:30]}")
    finally:
        kernel.out_dir = real_out        # type: ignore[assignment]

    print("\n⑦ 超时表：三个长工具各有自己的档")
    from agent_framework.agent import _TOOL_CALL_TIMEOUTS as T
    check(T.get("make_short_video") == 3600.0,
          "make_short_video 一小时（180 秒片子：生成 10 分钟 + 渲染 30 分钟）")
    check(T.get("render_short_film") == 3600.0, "render_short_film 只重渲，3600s")
    check(T.get("reshoot_shot") == 900.0, "reshoot_shot 只改一镜，900s")
    check(T.get("set_film_bgm") == 900.0, "set_film_bgm 只换音轨，900s")

    print("\n⑧ B 链真的摘了：两份白名单都不再有那三个名字，且两份仍逐项相同")
    import tomllib
    ex = Path(__file__).resolve().parents[1] / "examples" / "storyline"
    lists = {}
    for name in ("config.toml", "config.docker.toml"):
        with (ex / name).open("rb") as fh:
            cfg = tomllib.load(fh)
        lists[name] = set(cfg["local_mcp_server"]["available_nodes"])
    gone = {"plan_motion", "render_motion_code", "patch_motion_code"}
    check(not (lists["config.toml"] & gone),
          f"config.toml 里已摘（残留 {sorted(lists['config.toml'] & gone)}）")
    check(not (lists["config.docker.toml"] & gone),
          f"config.docker.toml 里已摘（残留 {sorted(lists['config.docker.toml'] & gone)}）")
    check(lists["config.toml"] == lists["config.docker.toml"],
          "两份白名单仍逐项相同（只改一份等于真机上没改）")
    check("render_video" in lists["config.toml"],
          "口播那条链（render_video）仍在——摘的是图形科普那三个，不是全部")

    print("\n⑨ 重渲回执带播放卡片契约（media_url + video），前端才渲染得出来")
    from agent_framework.hooks import _find_media
    from agent_framework.tools import short_video as sv

    tmp2 = Path(tempfile.mkdtemp(prefix="film-render-"))
    real_out2 = kernel.out_dir
    real_render, real_publish = sv.kernel.render, sv.deliver.publish
    seen: dict = {}

    async def fake_render(src, *, seconds, aspect):  # noqa: ANN001
        seen["seconds"], seen["aspect"] = seconds, aspect
        path = tmp2 / "render.mp4"
        path.write_bytes(b"x")
        return path, {"timings": {"render_ms": 1234}}

    async def fake_publish(path, *, storage=None, user_id=""):  # noqa: ANN001
        return {"url": "https://minio.local/renders/final.mp4?sig=1",
                "object_key": "renders/final.mp4", "bytes": 2048}

    kernel.out_dir = lambda: tmp2          # type: ignore[assignment]
    sv.kernel.render = fake_render         # type: ignore[assignment]
    sv.deliver.publish = fake_publish      # type: ignore[assignment]
    try:
        rid = project.new_id()
        project.save(rid, code="<Film />", prompt="重渲", seconds=30.0,
                     aspect="portrait", fps=30, plan={"title": "重渲片"}, secs=[3.0, 3.0],
                     kinds=["slide"], bodies=["<A />", "<B />"], audit={}, coverage={})
        out = json.loads(asyncio.run(
            # 类还在但不再上工具面（2026-10-27 起 `render_short_film` 由 MCP 节点提供）。
            # 这里直接调类，验的是「按工程重渲」这段逻辑本身；节点侧的契约由
            # `test_simple_node_contract.py` 守着。
            sv.RenderShortFilmTool(storage=None).execute(film_id=rid)))
        check(out.get("ok") is True, "重渲成功")
        check(out.get("media_url") == out.get("mp4_url")
              and "://" in str(out.get("media_url")),
              "media_url 与 mp4_url 同源且是链接（MediaCardHook 只认 media_url）")
        check(out.get("video") == "renders/final.mp4",
              "video 是对象键（读历史时按它现签，链接过期不丢片子）")
        check(out.get("duration") == 6.0,
              "时长按每镜秒数求和（3+3），不是用户当初要的 30 秒")
        check(_find_media(out) is not None,
              "MediaCardHook._find_media 能从回执里抓到卡片")
        check(seen == {"seconds": 6.0, "aspect": "portrait"},
              f"重渲入参用工程自己的秒数与画幅（{seen}）")
    finally:
        sv.kernel.render = real_render      # type: ignore[assignment]
        sv.deliver.publish = real_publish   # type: ignore[assignment]
        kernel.out_dir = real_out2          # type: ignore[assignment]

    print("\n⑩ make_short_video 把内部阶段接到进度 Hook，渲染终态不丢")
    tmp3 = Path(tempfile.mkdtemp(prefix="film-progress-"))
    real_out3 = kernel.out_dir
    real_make = sv.film.make_film
    real_render_publish = sv.pipeline.render_and_publish
    real_emit = sv.emit_video_progress
    progress_events: list[dict] = []
    seen_callback: dict = {}

    async def fake_make(prompt, *, on_stage=None, **kwargs):  # noqa: ANN001
        seen_callback["set"] = callable(on_stage)
        seen_callback["captions"] = kwargs.get("captions")
        seen_callback["seconds"] = kwargs.get("seconds")
        requested = kwargs.get("scenes") or {
            "shots": [{"sec": 3.0, "text": "一镜"}],
        }
        plan_shots = list(requested.get("shots") or [])
        secs = [float(row["sec"]) for row in plan_shots]
        total_sec = round(sum(secs), 3)
        seen_callback["total_sec"] = total_sec
        on_stage("plan", 0, 0)
        on_stage("scenes", 1, 1)
        on_stage("audit", 1, 1)
        return {
            "code": "<Film />",
            "plan": {
                "title": "进度测试",
                "tone": "#0a0c14",
                "shots": plan_shots,
                "scenes": [{"text": row["text"]} for row in plan_shots],
            },
            "shots": len(plan_shots),
            "secs": secs,
            "total_sec": total_sec,
            "transitions": ["cut"] * max(0, len(plan_shots) - 1),
            "bodies": ["<Shot />"] * len(plan_shots),
            "calls": len(plan_shots),
            "coverage": {},
            "audit": {"ratio": 1.0, "defects": [], "concerns": [], "bad": []},
            "voice": {},
            "variety": len(plan_shots),
        }

    async def fake_render_publish(film_id, **kwargs):  # noqa: ANN001
        cb = kwargs.get("on_stage")
        if cb:
            cb("render", 3, 10)
            cb("mux", 0, 1)
            cb("mux", 1, 1)
            cb("upload", 0, 1)
            cb("upload", 1, 1)
        return {
            "mp4_url": "https://minio.local/renders/progress.mp4?sig=1",
            "object_key": "renders/progress.mp4",
            "duration": seen_callback["total_sec"],
            "size_mb": 0.1,
            "voice": "none",
            "render_ms": 123,
        }

    async def fake_emit(**kwargs):  # noqa: ANN001
        progress_events.append(dict(kwargs))

    kernel.out_dir = lambda: tmp3          # type: ignore[assignment]
    sv.film.make_film = fake_make          # type: ignore[assignment]
    sv.pipeline.render_and_publish = fake_render_publish  # type: ignore[assignment]
    sv.emit_video_progress = fake_emit     # type: ignore[assignment]
    try:
        requested_scenes = {
            "shots": [
                {"sec": 3.0, "text": "一镜"},
                {"sec": 3.5, "text": "二镜"},
            ],
        }
        out = json.loads(asyncio.run(sv.MakeShortVideoTool(
            storage=None, graph_memory=None).execute(
                prompt="测试阶段进度", seconds=8, render=True, voice=False,
                captions=False, scenes=requested_scenes)))
        check(out.get("ok") is True and seen_callback.get("set") is True,
              "工具把 on_stage 传给媒体管线")
        check(seen_callback.get("captions") is False and out.get("captions") is False,
              "captions=false 传递到媒体管线并在回执中可见")
        check(seen_callback.get("seconds") == 6.5 and out.get("seconds") == 6.5,
              "有 scenes 时最终时长强制取全部镜头秒数之和，忽略冲突的 seconds")
        stages = [e["stage"] for e in progress_events]
        check(stages[:3] == ["plan", "scenes", "audit"],
              f"分镜、写镜、质检阶段按顺序回投：{stages}")
        check(stages.count("render") == 2
              and stages.index("render") < stages.index("render", stages.index("render") + 1),
              "渲染开始与逐帧进度各发一帧")
        check("mux" in stages and stages[-1] == "done",
              "合音轨、上传与最终完成阶段按序回投")
        check(out.get("media_url", "").endswith("sig=1"),
              "进度接线不影响最终成片回执")
    finally:
        sv.film.make_film = real_make                       # type: ignore[assignment]
        sv.pipeline.render_and_publish = real_render_publish  # type: ignore[assignment]
        sv.emit_video_progress = real_emit                  # type: ignore[assignment]
        kernel.out_dir = real_out3                          # type: ignore[assignment]

    print("\n11 输出契约：错镜数、空字幕、TTS 降级都不能冒充成功")
    requested = {
        "title": "用户分镜",
        "total_sec": 6.0,
        "shots": [
            {"sec": 3.0, "text": "慢动作拳击沙袋"},
            {"sec": 3.0, "text": "拳手剪影转身"},
        ],
    }
    contract_errors = _make_film_contract_errors({
        "shots": 2,
        "plan": {"shots": [
            {"text": "慢动作拳击沙袋"},
            {"text": "拳手剪影转身"},
        ]},
        "secs": [3.0, 3.0],
        "total_sec": 6.0,
        "voice": {
            "files": ["", ""],
            "failed": [1, 2],
            "degraded": True,
            "error": "TTS 全部失败",
        },
    }, expected_scenes=requested, voice_requested=True)
    check(any("TTS 未完整成功" in error for error in contract_errors),
          "TTS 失败产生硬契约错误，不再静默退回无声")
    check(any("配音文件不完整" in error for error in contract_errors),
          "空配音文件也计入硬契约错误")
    wrong_count = _make_film_contract_errors({
        "shots": 1,
        "plan": {"shots": [{"text": "慢动作拳击沙袋"}]},
        "secs": [3.0],
        "total_sec": 3.0,
        "voice": {"files": ["voice-1.wav"], "failed": []},
    }, expected_scenes=requested, voice_requested=True)
    check(any("请求 2 镜，实际 1 镜" in error for error in wrong_count),
          "镜头数变化在落工程前被拒绝")
    check(not any("请求 6s，实际 3s" in error for error in wrong_count),
          "有旁白时不再拿计划时长硬判总时长")
    voice_adjusted = _make_film_contract_errors({
        "shots": 2,
        "plan": {"shots": [
            {"text": "慢动作拳击沙袋"},
            {"text": "拳手剪影转身"},
        ]},
        "secs": [3.2, 3.2],
        "total_sec": 6.4,
        "voice": {"files": ["voice-1.wav", "voice-2.wav"], "failed": []},
    }, expected_scenes=requested, voice_requested=True)
    check(not voice_adjusted,
          "旁白实测时长可以自然覆盖计划镜长，不触发重复重渲染")
    empty_subtitle = _make_film_contract_errors({
        "shots": 1,
        "plan": {"shots": [{"text": ""}]},
        "secs": [3.0],
        "total_sec": 3.0,
        "voice": {"files": ["voice-1.wav"], "failed": []},
    }, expected_scenes=None, voice_requested=False)
    check(any("字幕为空" in error for error in empty_subtitle),
          "即使没传 scenes，空字幕也不能成功")

    tmp4 = Path(tempfile.mkdtemp(prefix="film-output-contract-"))
    real_out4 = kernel.out_dir
    real_make4 = sv.film.make_film
    real_render4 = sv.pipeline.render_and_publish
    real_emit4 = sv.emit_video_progress
    render_calls = {"n": 0}

    async def bad_tool_make(prompt, *, on_stage=None, **kwargs):  # noqa: ANN001
        return {
            "code": "<Film />",
            "plan": {"title": "错误结果", "shots": requested["shots"]},
            "shots": 2,
            "secs": [3.0, 3.0],
            "total_sec": 6.0,
            "transitions": ["cut"],
            "bodies": ["<A />", "<B />"],
            "calls": 2,
            "coverage": {},
            "audit": {"ratio": 1.0, "defects": [], "concerns": [], "bad": []},
            "voice": {
                "files": ["", ""],
                "failed": [1, 2],
                "degraded": True,
                "error": "TTS 全部失败",
            },
            "variety": 2,
        }

    async def should_not_render(film_id, **kwargs):  # noqa: ANN001
        render_calls["n"] += 1
        raise AssertionError("输出契约失败后不得渲染")

    async def emit4(**kwargs):  # noqa: ANN001
        return None

    kernel.out_dir = lambda: tmp4          # type: ignore[assignment]
    sv.film.make_film = bad_tool_make      # type: ignore[assignment]
    sv.pipeline.render_and_publish = should_not_render  # type: ignore[assignment]
    sv.emit_video_progress = emit4          # type: ignore[assignment]
    try:
        out = json.loads(asyncio.run(sv.MakeShortVideoTool(
            storage=None, graph_memory=None).execute(
                prompt="按用户分镜生成",
                seconds=6,
                render=True,
                voice=True,
                scenes={
                    "shots": [
                        {"sec": 3.0, "text": "慢动作拳击沙袋"},
                        {"sec": 3.0, "text": "拳手剪影转身"},
                    ],
                },
            )))
        check(out.get("ok") is False and out.get("stage") == "output_contract",
              "TTS 降级时工具返回结构化失败，不返回 ok=true")
        check(render_calls["n"] == 0, "契约失败发生在渲染之前")
        check(project.list_recent() == [],
              "契约失败不会登记一个可被当作成品的工程")
    finally:
        sv.film.make_film = real_make4                  # type: ignore[assignment]
        sv.pipeline.render_and_publish = real_render4   # type: ignore[assignment]
        sv.emit_video_progress = real_emit4             # type: ignore[assignment]
        kernel.out_dir = real_out4                      # type: ignore[assignment]

    print(f"\n{_CHECKS - _FAILS}/{_CHECKS} 通过")
    return 0 if _FAILS == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
