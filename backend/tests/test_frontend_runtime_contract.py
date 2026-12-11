"""Static contracts for frontend runtime safety and backend route integration."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = (ROOT / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
VITE = (ROOT / "frontend" / "vite.config.js").read_text(encoding="utf-8")


def test_frontend_runtime_contracts() -> None:
    assert "async function fetch(input, init)" in APP
    assert "response.status === 401" in APP
    assert "!pathname.startsWith(\"/auth/\")" in APP

    assert "async function loadMoreConvs()" in APP
    assert "/convs?limit=50&offset=0" in APP
    assert "convHasMore" in APP and "convNextOffset" in APP

    assert "if (uploading.value)" in APP
    assert "已有上传任务在进行" in APP

    assert "idleTick % 5 === 0" in APP
    for prefix in (
        "/auth", "/skills", "/mcp", "/preview", "/films",
        "/memory", "/memories", "/plans", "/prompts", "/tts",
    ):
        assert f'"{prefix}"' in VITE
