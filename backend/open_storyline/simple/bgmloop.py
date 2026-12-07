# -*- coding: utf-8 -*-
"""把一首曲子做成**接缝无缝**的循环源（长度 = 原长 − xf）。

从 `mix.py` 拆出来的（2026-10-28）：那是「挑歌 + 铺满 + 闪避」的编排文件，
而这一段是纯 ffmpeg 滤波图，判据、误差、参数各成一摊，混在一处已经越过单文件上限。

**为什么必须做**（2026-10-27）：原来直接用 `-stream_loop -1` 硬接。实测 90 秒的曲
铺 175 秒，t=90s 处 RMS 从 -15.5 dB 掉到 -26.7 dB（掉 11 dB），听感是"音乐断了一下"。
**为什么不串多个 `acrossfade`**：实测串三段只出 86 秒——接在 `acrossfade` 后面会吞掉
第三段。做法是"把尾巴淡进开头"：`[尾巴][开头]acrossfade` 得 xf 秒过渡块，再接原曲
中段 → 总长 `原长 − xf`；它末尾正好接得回开头，铺多少遍都不会断。
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from .ffmpeg import duration, run, run_atomic

#: 交叉淡化宽度的上下限（秒），按原长比例取中间值。
XFADE_MAX, XFADE_MIN, XFADE_RATIO = 2.0, 0.4, 0.03


def seamless_loop(bgm: Path, work: Path) -> Path:
    """返回接缝无缝的循环源文件；曲子太短（不值得做）时原样返回。"""
    dur = duration(bgm)
    xf = min(XFADE_MAX, max(XFADE_MIN, dur * XFADE_RATIO)) if dur > 0 else 0.0
    if dur <= xf * 3:
        return bgm                      # 太短，不值得做（也避免除零/越界）
    work.mkdir(parents=True, exist_ok=True)
    st = bgm.stat()
    digest = hashlib.sha1(
        f"{bgm.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:16]
    out = work / f"bgm-loop-{digest}.m4a"
    if out.is_file() and out.stat().st_size > 1024:
        return out
    # 不用 acrossfade：本机系统 ffmpeg 在这个滤镜上会直接访问冲突，
    # Remotion 的精简 ffmpeg 又根本没编进 acrossfade。改成三步落盘：
    # 先做 2 秒交叉块，再和原曲中段在两路输入上 concat。旧版 ffmpeg
    # 对“同一输入拆四路再 concat”的复杂图不稳，分步是可复现的。
    blend = work / f".bgm-loop-{digest}-{uuid.uuid4().hex}.wav"
    try:
        run(["-i", str(bgm), "-filter_complex",
             f"[0:a]atrim=0:{xf:.3f},asetpts=PTS-STARTPTS,"
             f"afade=t=in:st=0:d={xf:.3f}[head];"
             f"[0:a]atrim={dur - xf:.3f}:{dur:.3f},asetpts=PTS-STARTPTS,"
             f"afade=t=out:st=0:d={xf:.3f}[tail];"
             f"[tail][head]amix=inputs=2:duration=longest:"
             f"dropout_transition=0[blend]",
             "-map", "[blend]", "-ar", "48000", "-ac", "2", str(blend)])
        run_atomic(["-i", str(blend), "-i", str(bgm), "-filter_complex",
                    f"[1:a]atrim={xf:.3f}:{dur - xf:.3f},asetpts=PTS-STARTPTS[mid];"
                    f"[0:a][mid]concat=n=2:v=0:a=1[a]",
                    "-map", "[a]", "-ar", "48000", "-ac", "2",
                    "-c:a", "aac", "-b:a", "192k", str(out)], out)
    finally:
        blend.unlink(missing_ok=True)
    return out
