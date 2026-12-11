"""Static regression guard for the material-library upload UI.

Run: python tests/test_material_library_ui_contract.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "frontend" / "src" / "App.vue"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_checks = 0
_fails = 0


def check(condition: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if not condition:
        _fails += 1
    print(f"  {'✓' if condition else '✗'} {label}")


def main() -> None:
    source = APP.read_text(encoding="utf-8")

    status = source.find('v-if="libraryUploadMsg"')
    content = source.find('v-if="!materialFolder"', status)
    check(status >= 0 and content > status,
          "upload status and material content are separate independent branches")
    between = source[status:content]
    check('v-else-if="!materialFolder"' not in between,
          "upload status must not replace the library list with v-else-if")

    library_input = source.find('label class="lib-add-btn"')
    library_input = source.find("<input", library_input)
    input_tail = source[library_input:source.find("/>", library_input) + 2]
    check(':disabled="uploading"' not in input_tail,
          "library file input is not bound to the upload-state ref as disabled")
    check('@click="guardLibraryPick"' in source,
          "uploading state blocks a second pick at the label click boundary")

    last_materials = source.find('fetch("/materials"')
    materials_call = source[last_materials:last_materials + 220]
    check(last_materials >= 0 and 'cache: "no-store"' in materials_call,
          "/materials refresh bypasses the browser cache")

    picks = re.findall(r"libPicked\.value\.library\s*=\s*latestKind", source)
    check(len(picks) == 2,
          "file-picker and drag-drop both enter the uploaded kind folder")

    check(source.count('const origin = attach ? "chat" : "library"') == 1,
          "chat and library uploads keep distinct origins")
    check("return { ok, error, material }" in source,
          "upload result retains the material metadata used for navigation")
    check("items.push(result.material)" in source,
          "successful uploads expose their material metadata to the library UI")

    print(json.dumps({"checks": _checks, "failed": _fails}, ensure_ascii=False))
    if _fails:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
