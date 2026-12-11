"""Keep conversation attachments and material-library uploads separate.

Run: python tests/test_upload_scope_separation.py
"""

from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from fastapi.testclient import TestClient

from agent_framework.agent import Agent, AgentConfig
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT
from agent_framework.llm import ScriptedLLM
from agent_framework.mq import InMemoryMessageQueue
from agent_framework.server import create_app
from agent_framework.session import SessionManager
from agent_framework.storage import Storage, build_storage
from agent_framework.tool import ToolRegistry

_checks = 0
_fails = 0


def check(condition: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if not condition:
        _fails += 1
    print(f"  {'✓' if condition else '✗'} {label}")


def png_bytes() -> bytes:
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
        "IQAAAABJRU5ErkJggg==")


def storage_in(td: str) -> Storage:
    return build_storage("memory", cache_root=Path(td) / "cache",
                         workspace_root=Path(td) / "ws")


def make_agent(storage: Storage) -> Agent:
    return Agent(
        llm=ScriptedLLM(steps=[("answer", "x")]),
        registry=ToolRegistry(),
        session_manager=SessionManager(storage),
        context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
        config=AgentConfig(max_iterations=3),
        storage=storage,
    )


def register(client: TestClient) -> tuple[str, dict[str, str]]:
    body = client.post("/register", json={}).json()
    return body["user_id"], {"Authorization": f"Bearer {body['token']}"}


def material_ids(client: TestClient, headers: dict[str, str]) -> set[str]:
    body = client.get("/materials", headers=headers).json()
    return {m["material_id"] for m in body.get("materials", [])}


def main() -> None:
    payload = png_bytes()
    with tempfile.TemporaryDirectory() as td:
        storage = storage_in(td)
        app = create_app(
            make_agent(storage), InMemoryMessageQueue(), storage=storage,
            max_upload_mb=8, upload_sweep_sec=0,
        )
        with TestClient(app) as client:
            uid, headers = register(client)
            base = "/upload?conversation_id=c_scope"

            chat = client.post(base + "&filename=chat.png&origin=chat",
                               content=payload, headers=headers)
            check(chat.status_code == 200, f"chat upload 200 ({chat.status_code})")
            chat_id = chat.json()["material_id"]
            check(material_ids(client, headers) == set(),
                  "chat upload is absent from 素材库")
            resolved, denied = asyncio.run(storage.materials.resolve(
                [chat_id], user_id=uid, conv_id="c_scope"))
            check(len(resolved) == 1 and not denied,
                  "chat material still resolves as the current conversation attachment")

            library = client.post(base + "&filename=library.png&origin=library",
                                  content=payload, headers=headers)
            check(library.status_code == 200,
                  f"library upload 200 ({library.status_code})")
            library_id = library.json()["material_id"]
            check(material_ids(client, headers) == {library_id},
                  "library upload appears in 素材库")

            legacy = client.post(base + "&filename=legacy.png",
                                 content=payload, headers=headers)
            check(legacy.status_code == 200, f"legacy upload 200 ({legacy.status_code})")
            legacy_id = legacy.json()["material_id"]
            check(material_ids(client, headers) == {library_id, legacy_id},
                  "existing/default upload remains visible for compatibility")

            bad = client.post(base + "&filename=bad.png&origin=unknown",
                              content=payload, headers=headers)
            check(bad.status_code == 400, "unknown origin is rejected structurally")

            q = {
                "conversation_id": "c_chunked",
                "filename": "chunked-library.png",
                "size": str(len(payload)),
                "origin": "library",
            }
            init = client.post("/upload/init", params=q, headers=headers)
            check(init.status_code == 200, f"chunked library init 200 ({init.status_code})")
            session = init.json()
            check(session.get("origin") == "library",
                  "upload session persists the library purpose")
            part = client.put(
                "/upload/part",
                params={"upload_id": session["upload_id"], "part": "0"},
                content=payload,
                headers=headers,
            )
            check(part.status_code == 200, f"chunked part 200 ({part.status_code})")
            done = client.post(
                "/upload/complete",
                params={"upload_id": session["upload_id"]},
                headers=headers,
            )
            check(done.status_code == 200, f"chunked complete 200 ({done.status_code})")
            chunked_id = done.json()["material_id"]
            check(done.json().get("origin") == "library",
                  "chunked completion preserves library origin")
            check(chunked_id in material_ids(client, headers),
                  "chunked library upload appears in 素材库")

            same_name = {
                "conversation_id": "c_scope_resume",
                "filename": "same.png",
                "size": str(len(payload)),
            }
            lib_session = client.post(
                "/upload/init", params={**same_name, "origin": "library"},
                headers=headers).json()
            chat_session = client.post(
                "/upload/init", params={**same_name, "origin": "chat"},
                headers=headers).json()
            check(lib_session["upload_id"] != chat_session["upload_id"],
                  "resume sessions do not cross library/chat purposes")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    if _fails:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
