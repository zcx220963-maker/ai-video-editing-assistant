"""Offline tests for the official douyin-open-cli adapter.

Run: python tests/test_douyin_open_cli.py
No Douyin network, model, database, or media operation is used.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from agent_framework.douyin_open_cli import (  # noqa: E402
    CLI_PATH_ENV,
    DouyinCliError,
    DouyinOpenCli,
    extract_douyin_video_id,
    extract_high_quality_text,
    find_executable,
    is_douyin_url,
)

_checks = 0
_fails = 0


def check(condition: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if not condition:
        _fails += 1
    print(f"  {'✓' if condition else '✗'} {label}")


async def main() -> None:
    test_id = "7697563931107282217"
    check(
        extract_douyin_video_id(
            f"https://www.douyin.com/video/{test_id}?previous_page=app_code_link")
        == test_id,
        "full video URL extracts item ID",
    )
    check(
        extract_douyin_video_id(
            f'复制打开抖音 https://www.douyin.com/video/{test_id} 看看')
        == test_id,
        "share text extracts item ID",
    )
    check(
        extract_douyin_video_id(
            f'{{"itemId":"{test_id}","high_quality_text":"x"}}')
        == test_id,
        "page JSON extracts item ID",
    )
    check(
        extract_douyin_video_id("https://v.douyin.com/CT1SbSok2FQ/") == "",
        "short share URL is not guessed as an item ID",
    )
    check(is_douyin_url("https://v.douyin.com/a/"), "v.douyin.com recognized")
    check(is_douyin_url("https://www.douyin.com/video/1"), "www.douyin.com recognized")
    check(not is_douyin_url("https://douyin.com.evil.test/video/1"),
          "lookalike host rejected")

    check(
        extract_high_quality_text(
            {"data": {"result": {"high_quality_text": " 作品文案 "}}})
        == "作品文案",
        "nested high_quality_text extracted and trimmed",
    )
    check(
        extract_high_quality_text({"other": "x"}) == "",
        "missing text stays empty",
    )

    with tempfile.TemporaryDirectory(prefix="douyin_cli_test_") as tmp:
        fake_exe = Path(tmp) / "douyin-open-cli.exe"
        fake_exe.write_bytes(b"fake")
        previous = os.environ.get(CLI_PATH_ENV)
        os.environ[CLI_PATH_ENV] = str(fake_exe)
        try:
            check(find_executable() == str(fake_exe.resolve()),
                  "explicit environment path resolves installed CLI")
        finally:
            if previous is None:
                os.environ.pop(CLI_PATH_ENV, None)
            else:
                os.environ[CLI_PATH_ENV] = previous

        os.environ[CLI_PATH_ENV] = str(Path(tmp) / "missing.exe")
        try:
            find_executable()
            check(False, "invalid explicit CLI path must not fall back")
        except DouyinCliError as exc:
            check(exc.code == "DOUYIN_CLI_NOT_FOUND",
                  "invalid explicit CLI path fails closed")
        finally:
            if previous is None:
                os.environ.pop(CLI_PATH_ENV, None)
            else:
                os.environ[CLI_PATH_ENV] = previous

    calls: list[tuple[str, ...]] = []

    async def fake_runner(executable, args, timeout, max_output_bytes):
        calls.append(args)
        return (
            0,
            '{"ok":true,"data":{"high_quality_text":"测试文案"}}',
            "",
        )

    cli = DouyinOpenCli(
        executable=sys.executable,
        runner=fake_runner,
    )
    payload = await cli.video_text(test_id)
    check(payload["ok"] is True, "video_text returns parsed JSON")
    check(
        calls == [
            ("video", "parse", "--video-id", test_id, "--output", "json"),
        ],
        "video_text uses the official parse command without raw --data",
    )

    async def bad_id_runner(executable, args, timeout, max_output_bytes):
        raise AssertionError("invalid ID must fail before subprocess execution")

    invalid = DouyinOpenCli(
        executable=sys.executable,
        runner=bad_id_runner,
    )
    try:
        await invalid.video_text("../not-an-id")
        check(False, "invalid item ID rejected")
    except DouyinCliError as exc:
        check(exc.code == "DOUYIN_VIDEO_ID_INVALID",
              "invalid item ID has stable error code")

    async def invalid_json_runner(executable, args, timeout, max_output_bytes):
        return 1, "not-json", "friendly error"

    invalid_json = DouyinOpenCli(
        executable=sys.executable,
        runner=invalid_json_runner,
    )
    try:
        await invalid_json.auth_status()
        check(False, "invalid JSON rejected")
    except DouyinCliError as exc:
        check(exc.code == "DOUYIN_CLI_INVALID_JSON",
              "invalid JSON has stable error code")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    if _fails:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
