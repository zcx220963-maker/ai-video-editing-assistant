"""SKILL 技能系统：技能库在 PG（skills / skill_files），附件字节在 MinIO，渐进式加载。

对应设计文档「SKILL 技能系统」+ spec §3.13、§4：
- 一个技能 = skills 表一行（name / description / frontmatter / body）
  + skill_files 若干附件行，附件字节存对象存储键 skills/{name}/{relpath}。
- 渐进式加载：先由 SkillManifestContextSource 注入【轻量清单】(<skills> XML，每个技能
  只有名字 + **一句话**摘要；整段 description 是随正文一起按需取的)；LLM 命中后用
  load_skill 拉【完整正文】，附件再按需 load_skill(name, path=相对路径) 取，避免一次
  塞满上下文。清单总长有结构上限，装得多了超出的部分不进清单、由 find_skill 搜。
- frontmatter always=true 且可用的技能，正文常驻注入，无需再 load。
- 依赖不满足（如缺 CLI: curl）→ available=false，不加载。
- 本地目录只是【导入源】(sync_from_dir)：扫盘 → 正文进表、附件进对象存储。
  读路径不碰磁盘，多实例从同一张表读到一致清单。
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Sequence

from .compress import SKILL_INDEX_END
from .storage import StorageUnavailable
from .tool import Tool

# 与 hooks.py 同一根 logger：技能生命周期里的「尽力而为」失败只留痕，不打断动作
logger = logging.getLogger("agent_framework")

# requirement token（如 "CLI: curl" / "ENV: KEY"）-> (是否满足, 说明)
RequirementChecker = Callable[[str], "tuple[bool, str]"]


def default_requirement_checker(token: str) -> tuple[bool, str]:
    t = token.strip()
    if ":" in t:
        prefix, _, arg = t.partition(":")
        prefix, arg = prefix.strip().upper(), arg.strip()
    else:
        prefix, arg = "CLI", t
    if prefix in ("CLI", "CMD", "COMMAND"):
        return shutil.which(arg) is not None, f"CLI: {arg}"
    if prefix == "ENV":
        return bool(os.getenv(arg)), f"ENV: {arg}"
    # 未知前缀按**不满足**处理（R13 fail-closed）。
    # 以前是 True：装了带 `MCP: xxx` / `PY: foo` 这类写法的技能时，「检查不了」
    # 被当成「检查通过」，技能带着没装好的依赖被注入正文，真机表现是模型照着
    # 说明书调一个根本不存在的工具。宁可少注入一份技能（日志里有原因），
    # 也不要让它带着假前提开工。
    logger.warning("技能依赖前缀不认识，按不可用处理：%s", t)
    return False, f"未知依赖类型: {t}"


#: 常驻清单里**每个技能**那一行摘要的字节上限。
#:
#: 清单是索引，不是说明书：模型看它只决定「要不要 load_skill」，而 load_skill 会把
#: 整段 description 原样回给它（见 `load_skill` 的抬头）。所以清单里没有理由放整段。
#: 真机账（2026-10-22）：用户从外部装了 7 份技能，它们的 description 本身就是整段
#: 提示词（最长 1,175 B），`<skills>` 从 3,156 B 涨到 **9,408 B**，顶穿闸㉓，
#: 用户连一句话都发不出去——而涨的这 6 KB 里，模型真正用来「挑不挑这份技能」的
#: 只有每份的头一句。160 B ≈ 53 个汉字，够说清「这份技能干什么用」。
_CATALOG_SUMMARY_BYTES = 160

#: 整份 `<skills>` 清单的**结构上限**（字节，按清单正文计；always 技能的正文不算，
#: 它们走 ``skill_instructions`` 那一块单独记账）。
#:
#: 为什么要有它：只砍单条不封顶，清单仍随「用户装了多少份」线性上涨——100 份技能
#: 又是 25 KB，闸㉓ 迟早再红一次，然后又得有人去抬预算。装了这么多份时，正确的
#: 做法不是把索引写得更长，而是**不再常驻列出**：超出的技能用 `find_skill` 搜
#: （名字/说明/正文都能搜），命中后照样 `load_skill`。这也是 Claude Code / Codex
#: 那一类 agent 的做法——常驻的是「核心那几份」的索引，长尾靠检索。
_CATALOG_MAX_BYTES = 5_200


@dataclass
class Skill:
    name: str
    description: str
    always: bool
    location: str                 # 附件前缀（对象存储键面）；SKILL.md 是正文的别名
    body: str                     # skills.body（frontmatter 之后的正文）
    requires: list[str] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)   # skill_files 行
    available: bool = True
    unavailable_reason: str = ""
    display: str = ""             # frontmatter display：面向用户的中文名
    declared_sections: list[str] = field(default_factory=list)  # frontmatter sections：
    # `kind` 把「流程技能 / 能力技能 / 风格包」分开：流程技能写死分镜与闸，风格包只是
    # 视觉契约（manifest + 正文），不能互相顶替。缺省 workflow 让既有技能一个字段都不用改。
    kind: str = "workflow"
    # 风格包的机器可读契约：模板名、色板、构图、贯穿道具、字幕位。允许 API 写 dict、
    # 磁盘 frontmatter 写一行 JSON 字符串——两种都在 `_to_skill` 归一到 dict。
    style_manifest: dict[str, Any] = field(default_factory=dict)
    owner_user_id: str | None = None   # None = 系统内置；非空 = 该用户私有
    # 分段归属（frontmatter `readers:`，形如 `code-manual=writer, film-knobs=both`）：
    # **这一段是给谁看的**。只影响分段目录上的一行标签，不删正文、不拦读取。
    # 真机账（2026-10-21，run 006aa898d4fa）：规划轮 68 次迭代全在 load_skill，
    # 单次 prompt 到 195K token、累计 8.77M——其中 23.5 KB 是「怎么写一镜代码」的
    # 手册，而规划轮交的是 brief，代码由 `shot_writer._contract()` 从同一份正文里
    # 按标题截取后逐镜喂给写手。目录写成什么样，模型就读多少；标了 writer 的块
    # 就是告诉它这一块不用读，而不是不给它读。
    readers: dict[str, str] = field(default_factory=dict)
    # frontmatter `summary:`：清单里用的那一句话。没写就从 description 取第一句
    # （见 `catalog_summary`）——**这一条是可选增量**，既有技能一个字段都不用改。
    summary: str = ""

    # ---- 分段键（T42，§5.7 第②条）----

    @property
    def section_names(self) -> list[str]:
        """正文里**真出现**的分段名（按出现顺序；无标记就是空表）。

        与 ``declared_sections`` 是两件事：declared 是 frontmatter 里那份声明，
        这里是正文里真切的块。两者不一致说明有人加/删了块没改声明（或反过来）——
        对账靠 `tests/test_skill.py`，这里只如实报。
        """
        return list(split_sections(self.body)[1])

    def assemble(self, sections: Iterable[str] = ()) -> str:
        """按需拼正文：**标记之外的正文 + 这次点名要的那几块**（T42）。

        没有分段标记的技能（今天绝大多数）原样返回 ``body``——这一层是**纯增益**，
        不改变任何既有技能的内容。
        """
        return assemble_sections(self.body, sections)

    def catalog_summary(self, limit: int = _CATALOG_SUMMARY_BYTES) -> str:
        """清单里那一行摘要：frontmatter ``summary:`` → description 的第一句 → 整段，
        再按 UTF-8 字节截到 ``limit``（截断处带「…」，好让模型知道后面还有）。

        取「第一句」而不是「前 N 个字」：外部技能的 description 常是「一句话定位 +
        三大段细则」，第一句恰好是定位句；硬切前 160 B 会切在第二段的半句上，读起来
        像被截坏的句子。切句找的是「。；！？换行」，以及英文的「. 」——不引入分句库。
        """
        text = (self.summary or "").strip()
        if not text:
            text = (self.description or "").strip()
            cut = len(text)
            for mark in ("。", "；", "！", "？", "\n", ". ", "; "):
                start = 0
                while True:
                    i = text.find(mark, start)
                    if i <= 0:
                        break
                    if mark in (". ", "; "):
                        # 「e.g.」「i.e.」「Mr.」这类缩写不是句末：点前面那个词太短
                        # 就放过这一处、往后找。真机见过切在「library (e.g.」上。
                        word = text[max(0, i - 12):i].rsplit(" ", 1)[-1].strip("(")
                        if (len(word) <= 3 and word.isalpha()) or ("." in word and len(word) <= 5):
                            start = i + 1
                            continue
                    cut = min(cut, i + len(mark.strip()) or i + 1)
                    break
            text = text[:cut].strip()
        raw = text.encode("utf-8")
        if len(raw) <= limit:
            return text
        # 按 UTF-8 边界砍（`ignore` 把砍半的那个字符丢掉），留 3 B 给省略号
        head = raw[:max(limit - 3, 0)].decode("utf-8", "ignore").rstrip()
        # 英文按字节砍容易砍在词中间（真机：「…frame by frame w…」）：末字仍是
        # 字母/数字、且近处有空格，就退到那个空格——中文没有空格，这条不触发。
        if head and head[-1].isascii() and head[-1].isalnum():
            sp = head.rfind(" ")
            if sp > 0 and len(head) - sp <= 30:
                head = head[:sp].rstrip()
        return head + "…"

    def manifest_lines(self) -> str:
        """清单里的一个技能块：名字 + 一句话摘要 + 位置。

        摘要（不是整段 description）是**刻意的**：整段随 `load_skill` 一起给，
        见模块头部与 `_CATALOG_SUMMARY_BYTES` 的账。
        """
        attr = "true" if self.available else "false"
        lines = [
            f'  <skill available="{attr}">',
            f"    <name>{self.name}</name>",
        ]
        if self.display:
            lines.append(f"    <display>{self.display}</display>")
        lines += [
            f"    <description>{self.catalog_summary()}</description>",
            f"    <location>{self.location}</location>",
        ]
        if not self.available and self.requires:
            lines.append(f"    <requires>{'; '.join(self.requires)}</requires>")
        lines.append("  </skill>")
        return "\n".join(lines)


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """frontmatter 解析：优先 PyYAML（R13），失败回退极简 key:value。

    为什么留回退：PyYAML 不是硬依赖，而「整份技能读不出来」比「多行 tags 解析不了」
    严重得多——回退路径只丢高级语法，不丢技能。

    为什么把值**一律拍平成字符串**：下游（`_parse_requires` / `_is_true` /
    `declared_sections`）都按字符串写。YAML 会给出 list/bool/None，直接透传会让
    `requires: [CLI: ffmpeg]` 变成对 list 调 `.strip()`。这里统一拍平，
    「YAML 只是写法更宽松，读出来的形状不变」。
    """
    meta: dict[str, Any] = {}
    if not text.startswith("---"):
        return meta, text.strip()
    lines = text.splitlines()
    i = 1
    while i < len(lines) and lines[i].strip() != "---":
        i += 1
    raw = "\n".join(lines[1:i])
    body = "\n".join(lines[i + 1:]).strip() if i < len(lines) else ""

    def _flat(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return ", ".join(str(v) for v in value)
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    try:
        import yaml

        got = yaml.safe_load(raw) if raw.strip() else {}
        if isinstance(got, dict):
            return {str(k): _flat(v) for k, v in got.items()}, body
    except Exception:  # noqa: BLE001  没装 PyYAML 或 YAML 写坏了 → 回退
        pass

    for line in raw.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta, body


def _parse_requires(raw: str) -> list[str]:
    """解析 requires：支持 'CLI: curl'、'CLI: curl, ENV: KEY'、'[...]'。"""
    raw = raw.strip().strip("[]")
    if not raw:
        return []
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _is_true(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def _parse_readers(raw: Any) -> dict[str, str]:
    """解析 frontmatter 的 ``readers:``：``code-manual=writer, film-knobs=both``。

    与 ``_parse_sections`` 同一种「一行逗号分隔」，只是值是归属而不是布尔。
    认得的归属只有三种：``writer``（逐镜写码侧）、``planner``（规划侧）、``both``；
    写别的词**原样保留**、目录上按「不属于任何一侧」不打标签——归属是给人看的
    说明，写错一个词不值得让整份技能加载失败。
    """
    out: dict[str, str] = {}
    for tok in str(raw or "").replace(";", ",").split(","):
        key, _, val = tok.partition("=")
        key, val = key.strip().strip("\"'"), val.strip().strip("\"'").lower()
        if key and val:
            out[key] = val
    return out


def _parse_sections(raw: Any) -> list[str]:
    """解析 frontmatter 的 ``sections:``：``image-channel, sound-design`` 这种一行清单。

    为什么沿用 ``_parse_requires`` 那种「一行逗号分隔」而不是 YAML 列表：frontmatter
    解析器是**极简的** ``key: value``（多行列表它读不了，读不了就会静默丢掉后半段）。
    要写多行列表就得先把解析器换成 YAML 库，而那会把「改一行 frontmatter」的代价从
    评审换到「依赖 + 换行缩进的坑」上——为六个名字不值这个价。
    """
    raw = str(raw or "").strip().strip("[]")
    return [tok.strip().strip("\"'") for tok in raw.split(",") if tok.strip()]


def _parse_manifest(raw: Any) -> dict[str, Any]:
    """风格包 manifest：PG 里可能是 jsonb 对象，磁盘 frontmatter 里是一行 JSON。

    解析失败返回空 dict 而不是抛：风格包损坏只该退化成「没有风格包」，不该让整个
    技能列表都读不出来（技能清单是启动路径的一部分）。
    """
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            got = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return dict(got) if isinstance(got, Mapping) else {}
    return {}


# --------------------------------------------------------------------------


_H1_RE = re.compile(r"(?m)^#\s+(.+?)\s*$")
_PAREN_RE = re.compile(r"[（(][^）)]{0,24}[）)]")
_NAME_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.\-]+\s*[：:]\s*")
_QUOTED_RE = re.compile(r"[「『《]([^」』》]{2,12})[」』》]")
_LEAF_NUM_RE = re.compile(r"^[\d０-９]+[-_—.\s]*")

#: 这些目录名是结构，不是能力。中文名一定不是它们，但保险起见列一份。
_GENERIC_DIRS = {"styles", "demos", "references", "pipeline", "scripts",
                 "examples", "knowledge", "assets", "tests", "lib", "docs",
                 "templates", "prompts", "site", "harness", "config"}


def _cjk_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", str(text or "")))


def derive_display(frontmatter: Any, body: str, name: str) -> str:
    """技能的中文名：frontmatter 没写就从正文的一级标题里取。

    **为什么要在读取时派生，而不是导入时写回库**：写回要 `upsert` 整行（会重写
    `skill_files`），而且派生的东西是推测——一旦写死，用户以后改了正文也对不上。
    读取时算一次，零成本、零维护，用户手写的 `display` 永远优先。

    真机（2026-10-23）：用户拖进来的 7 份社区技能里 5 份 `display` 是空的，
    `find_skill` 只能显示 slug（`dashi-animationstyle`），模型没法判断它是什么。
    而它们的正文一级标题都写得挺好——「艺术动画」「代码动画工坊」
    「风格动画（《大师的AI小灶》出品）」，去掉 `name：` 前缀与括号补充就能用。
    """
    fm = frontmatter if isinstance(frontmatter, Mapping) else {}
    got = str(fm.get("display") or "").strip()
    if got:
        return got
    m = _H1_RE.search(str(body or ""))
    if m:
        text = _NAME_PREFIX_RE.sub("", m.group(1).strip())
        text = _PAREN_RE.sub("", text).strip()
        text = text.strip(" ·—-—")
        if 2 <= len(text) <= 24 and _cjk_count(text) >= 2:
            return text
    return name


def capability_phrases(frontmatter: Any, body: str,
                       files: Any, *, limit: int = 8) -> list[str]:
    """技能「自称」的能力名——自动挂载时的触发词来源。

    两个来源，都来自文件本身，不需要人写：

    1. **附件里的中文目录名 / 文件名**。社区技能几乎都是「一种能力一个目录」：
       `dashi/styles/复古剪纸/模板.html`、`mg/demos/01-flat-vector/`。
       这些中文目录名就是它 7 套画风的名字。
    2. **正文里被「」『』《》包住的短语**。技能作者写「做旧」这类词时习惯加引号。

    为什么不从 `##` 小标题取：实测七份里小标题几乎全是流程（「第 0 步：检查环境」
    「工作目录」「遇到这些情况」），当触发词只会把匹配搞脏。
    """
    out: list[str] = []
    leaves: list[str] = []
    for f in (files or []):
        rel = str((f or {}).get("relpath") or "").replace("\\", "/")
        if not rel:
            continue
        parts = [p for p in rel.split("/") if p]
        dirs, leaf = parts[:-1], (parts[-1] if parts else "")
        for p in dirs:
            if p.lower() in _GENERIC_DIRS:
                continue
            if 2 <= len(p) <= 12 and _cjk_count(p) >= 2:
                out.append(p)
        if leaf:
            stem = _LEAF_NUM_RE.sub("", leaf.rsplit(".", 1)[0]).strip(" -_")
            if 2 <= len(stem) <= 12 and _cjk_count(stem) >= 2:
                leaves.append(stem)
    # 文件名按「跨目录重复次数」筛：`styles/A/模板.html`、`styles/B/模板.html` 里的
    # 「模板」是结构不是能力。同名的叶子出现在 ≥3 个不同目录就当它是模板文件，
    # 丢掉；只在一个目录里出现的（「拆解」「复古剪纸」）才是真能力名。
    freq: dict[str, int] = {}
    for stem in set(leaves):
        freq[stem] = leaves.count(stem)
    out.extend(s for s in leaves if freq.get(s, 0) < 3)
    for m in _QUOTED_RE.finditer(str(body or "")):
        p = m.group(1).strip()
        if 2 <= len(p) <= 12:
            out.append(p)
    seen: list[str] = []
    for p in out:
        if p not in seen:
            seen.append(p)
        if len(seen) >= limit:
            break
    return seen


# --------------------------------------------------------------------------
# 分段键（T42，§5.7 第②条）：正文里单独成行的 `<!-- section: <name> -->` 起一块，
# 块到下一个标记、`<!-- /section -->` 或文末为止。**标记之外的正文 = 默认注入集**。
#
# 为什么默认集是「标记之外」而不是「标了 default 的那些」：加一节说明是**增**动作，
# 而「默认发什么」是**既有行为**。按这个方向定，新写的一节天生不进默认集（T36 那三节
# 就是这么加的），既有技能一个字都不用标、行为逐字不变（没有标记 → 整份正文照发）
# ——反过来定的话，每加一节都要回头去数「默认集里原来有哪些」，那才是漂移的入口。
#
# 为什么有收尾标记 `<!-- /section -->`：没有它，块只能一路排到文末，于是「中间抽掉一段、
# 后面接着回默认集」这件事写不出来（`motion_explainer` 要抽的三段就散在正文中段：
# 整片开关、资产与图像通道、闸⑪）。收尾标记之后的行重新算默认集，**不写它就等于
# 「一直到下一个标记」**——两种写法都存在，是刻意的：末尾的块不必再多写一个收尾标记。
#
# 为什么标记用注释形而不是 `# 标题`：标题是**给人看的排版**，注释是**给机器看的身份**。
# 拿 `# 一镜只有七栏` 这种标题当分段键，等于把「改标题措辞」变成「改注入行为」——
# 技能正文的措辞本来就是最常改的东西。
_SECTION_MARK = re.compile(r"^<!--\s*section:\s*([A-Za-z0-9_.\-]+)\s*-->\s*$")
_SECTION_END = re.compile(r"^<!--\s*/section\s*-->\s*$")


def _section_pieces(body: str) -> list[tuple[str | None, str]]:
    """正文 → ``[(段名或 None, 文本)]``（按出现顺序；``None`` = 标记之外的默认集）。"""
    pieces: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in (body or "").splitlines():
        m = _SECTION_MARK.match(line.strip())
        if m:
            pieces.append((m.group(1), []))
            continue
        if _SECTION_END.match(line.strip()):
            pieces.append((None, []))
            continue
        pieces[-1][1].append(line)
    return [(name, "\n".join(lines).strip()) for name, lines in pieces]


def split_sections(body: str) -> tuple[str, list[str]]:
    """正文 → ``(默认集文本, 分段名清单)``。没有标记时分段名清单为空。"""
    base: list[str] = []
    names: list[str] = []
    for name, text in _section_pieces(body):
        if name is None:
            base.append(text)
        else:
            names.append(name)
    return "\n\n".join(t for t in base if t), names


def assemble_sections(body: str, sections: Iterable[str] = ()) -> str:
    """默认集 + 这次点名要的那几块（保正文原序）；**没有分段标记时原样返回**。

    要一个本技能没有的段名时**静默跳过**，不报错：段名是「通道/特性键」（计划里用了
    图像通道 → 要 ``image-channel``），同一个键在不同技能里写不写那一段是各技能的
    自由——十二份技能各自只认自己有的那几块，调用方不必先问清单。
    """
    want = {str(s).strip() for s in (sections or ()) if str(s).strip()}
    pieces = _section_pieces(body)
    if not any(name for name, _ in pieces):
        return body
    out = [text for name, text in pieces
           if text and (name is None or name in want)]
    return "\n\n".join(out)


def section_text(body: str, name: str) -> str | None:
    """**单取一块**：那个分段键对应的正文，没有这一块时回 ``None``。

    与 ``assemble_sections`` 的分工：那一个是「默认集 + 点名的块」——它服务的场景是
    **整份注入**（模型还没开口，服务端先替它把该带的带上）；这一条服务的场景是
    **模型自己点名**（``load_skill(name, section=…)``），回的就该只是那一块：
    想省字节才点名，再顺手把默认集塞回去就等于没省。
    """
    key = str(name or "").strip()
    if not key:
        return None
    for piece, text in _section_pieces(body):
        if piece == key:
            return text
    return None


def section_catalog(body: str) -> list[tuple[str, str, int]]:
    """分段目录：``[(键名, 小节标题, 字节数)]``（按正文原序）；没标记就回空表。

    为什么服务端要主动给这份目录（而不是等模型去问）：分段键是**服务端与技能之间的
    约定**（``<!-- section: film-knobs -->``），模型在白名单、schema、附件清单里都
    查不到它。不给目录，模型只知道「有一份技能」，不知道里面还有几块可以单取——
    那就退化成整份加载，分块等于没分。
    """
    out: list[tuple[str, str, int]] = []
    for name, text in _section_pieces(body):
        if not name:
            continue
        title = next((ln.strip().lstrip("#").strip()
                      for ln in text.splitlines() if ln.startswith("#")), "")
        out.append((name, title[:40], len(text.encode("utf-8"))))
    return out


def section_directory_line(body: str, *, planned: Iterable[str] = (),
                           included: bool | None = True,
                           readers: Mapping[str, str] | None = None) -> str:
    """一行式的分段目录（含「本轮计划用得上哪几块」），没标记就回空串。

    ``planned`` 是 ``plan.skills.sections_for_plan`` 的读法（本轮计划命中的那几块）。
    它从「强制注入」降成这里的**一句提示**：计划读了哪几步就该用到哪些块，这件事
    服务端知道、模型不知道，所以必须说出来；但**要不要取、取哪几块由模型自己定**
    （§2.2：技能的视角还给模型）。取法就写在同一行里。

    ``included``：这一行跟着的那份正文里**有没有**这几块。三种真话——
    ``True`` 整份加载给的是全文；``False`` = ``preload_skills`` 给的是默认集
    （不含）；``None`` = 正文超过整份上限、这次只给目录，正文根本没随附。
    说反了模型会拿"上面那份里就有"去上面找。

    ``readers``（frontmatter ``readers:``）给每块打一个归属标签；今天只标
    ``writer``——「逐镜写码侧」。**这是说明，不是闸**：标了的块照样能取，只是
    目录上先告诉它「这一块系统会直接喂给写手，规划阶段不用读」。真机上规划模型
    看到 10 块无名目的条目就一块一块顺读，读到硬上限还在空转；把「谁需要」写在
    目录里，比等它读完再提醒省得多。
    """
    rows = section_catalog(body)
    if not rows:
        return ""
    want = {str(s).strip() for s in (planned or ()) if str(s).strip()}
    tag_of = {str(k): str(v).strip().lower() for k, v in (readers or {}).items()}
    parts = [f"{name}（{title or '—'}，{size} B）"
             + ("·写手侧" if tag_of.get(name) == "writer" else "")
             + ("**本轮计划用得上**" if name in want else "")
             for name, title, size in rows]
    where = ("这一份正文里也有它们" if included is True
             else "**上面这份正文里没有它们**，要就照下面取" if included is False
             else "**这次只给了目录，正文没有随附**，要就照下面取")
    note = ("标『写手侧』的那几块是**逐镜写码的规范**（组件、画法、动效阈值）——系统会把"
            "同一份正文里这几块直接喂给写手，规划阶段交的是每镜 brief，不用读它们。"
            if any(v == "writer" for v in tag_of.values()) else "")
    return (f"\n\n（这份技能按小节分了几块：{'；'.join(parts)}。{where}——"
            f'要哪一块单独取：load_skill(name=..., section=键名)；'
            f"为其中一块翻整份（几十 KB、一次就把上下文预算吃掉大半）不划算。{note}）")


async def _one_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


class SkillLoader:
    """读路径：skills/skill_files 两张表 + 对象存储附件；本地目录仅作导入源。"""

    def __init__(self, storage: Any, *,
                 checker: RequirementChecker = default_requirement_checker) -> None:
        self._skills = storage.skills
        self._objects = storage.objects
        self._checker = checker
        #: 导入完成后的**可选**回调：`async (names, owner_user_id) -> None`。
        #:
        #: 2026-10-23：技能包里带的 `.tsx` 要登记成可 import 的模板（见
        #: `skill_templates.py`）。登记逻辑依赖渲染容器与 `style_templates`，
        #: 属于产品层，不该沉进这个「读路径」模块——所以留成注入点：没接就是
        #: 今天的行为，一个字节都不变；接了才多跑一步。**回调抛错不拦导入**：
        #: 技能装不上比少登记一个组件坏得多。
        self.on_imported: Any = None
        #: 最近一次导入里「组件 → 模板」的回执（`{技能名: {registered, skipped, warnings}}`）。
        #: 上传接口把它并进响应，用户才知道包里那几个 `.tsx` 有没有变成可 import 的组件。
        self.last_import_report: dict[str, Any] = {}

    @staticmethod
    def object_key(name: str, relpath: str) -> str:
        return f"skills/{name}/{relpath}"

    def _to_skill(self, row: dict[str, Any]) -> Skill:
        fm = row.get("frontmatter") or {}
        requires = _parse_requires(str(fm.get("requires", "")))
        available, reason = self._check(requires)
        return Skill(
            name=row["name"],
            description=row.get("description") or str(fm.get("description", "")),
            always=_is_true(fm.get("always", "")),
            location=self.object_key(row["name"], "SKILL.md"),
            body=row.get("body") or "",
            requires=requires,
            files=list(row.get("files") or []),
            available=available,
            unavailable_reason=reason,
            display=str(fm.get("display", "") or "") or derive_display(
                fm, row.get("body") or "", row["name"]),
            # frontmatter 的 `sections:` 是**声明**（一行逗号分隔的名字），正文里那几个
            # `<!-- section: … -->` 块是**事实**。两份都要有：声明让人一眼看得出这个技能
            # 分了哪几块，事实保证块真的存在——对账（声明 ⊆ 事实、事实 ⊆ 声明）由
            # `tests/test_skill.py` 判红，不许只写一头。
            declared_sections=_parse_sections(fm.get("sections", "")),
            readers=_parse_readers(fm.get("readers", "")),
            kind=str(fm.get("kind") or "workflow").strip() or "workflow",
            style_manifest=_parse_manifest(fm.get("style_manifest")),
            owner_user_id=row.get("owner_user_id"),
            summary=str(fm.get("summary", "") or ""),
        )

    async def discover(self, user_id: str | None = None) -> list[Skill]:
        return [self._to_skill(r) for r in await self._skills.list(user_id)]

    async def get(self, name: str) -> Skill | None:
        row = await self._skills.get(name)
        return self._to_skill(row) if row else None

    def _find_file(self, skill: Skill, relpath: str) -> dict | None:
        """技能附件的寻址：正文里的裸 relpath 也能命中登记在 `demos/` 下的那份。

        `shots/INDEX.md` 的 demo 栏写的是 `rhythm/panel-grid-moves/X.tsx`，而
        `skill_files` 登记的是 `demos/rhythm/panel-grid-moves/X.tsx`——照抄索引就
        取不到附件（真机 run 97c1289eba35：三镜连试两次被拒后停手）。
        """
        files = skill.files
        rel = str(relpath or "").strip().lstrip("./").replace("\\", "/")
        bare = rel[len("demos/"):] if rel.startswith("demos/") else rel
        for cand in (rel, f"demos/{bare}", bare):
            entry = next((f for f in files if f["relpath"] == cand), None)
            if entry is not None:
                return entry
        low = {f["relpath"].lower(): f for f in files}
        for cand in (rel.lower(), f"demos/{bare}".lower()):
            if cand in low:
                return low[cand]
        # 文件名拼错了目录、或拿卡名拼了文件名：按文件名唯一命中，再按「这张卡的目录里
        # 只有一份 .tsx」唯一命中。都不唯一就不猜（猜错比报错更难查）。
        base = bare.rsplit("/", 1)[-1].lower()
        by_base = [f for f in files if f["relpath"].lower().rsplit("/", 1)[-1] == base]
        if len(by_base) == 1:
            return by_base[0]
        folder = bare.rsplit("/", 1)[0].lower() if "/" in bare else ""
        if folder:
            in_dir = [f for f in files
                      if f["relpath"].lower().startswith(f"demos/{folder}/")
                      and f["relpath"].lower().endswith(".tsx")]
            if len(in_dir) == 1:
                return in_dir[0]
        return None

    async def read_attachment(self, skill: Skill, relpath: str) -> bytes:
        """按 skill_files 登记的 object_key 取附件字节——只认表里在案的 relpath。"""
        entry = self._find_file(skill, relpath)
        if entry is None:
            raise KeyError(f"技能 {skill.name} 无附件 {relpath!r}")
        data = b""
        async for chunk in self._objects.get_stream(entry["object_key"]):
            data += chunk
        return data

    async def attachment_url(self, skill: Skill, relpath: str, ttl_sec: int = 3600) -> str:
        """非文本附件给一个临时读链接，而不是把字节塞回上下文。"""
        entry = self._find_file(skill, relpath)
        if entry is None:
            raise KeyError(f"技能 {skill.name} 无附件 {relpath!r}")
        return await self._objects.presign_get(entry["object_key"], ttl_sec=ttl_sec)

    async def sync_from_dir(self, skills_dir: str | Path,
                            *, owner_user_id: str | None = None) -> list[str]:
        """导入源 → 库里一份：正文 upsert 进 skills，SKILL.md 以外的文件进对象存储。

        幂等：同名技能整体覆盖（附件清单以最新一次导入为准）。
        owner_user_id 为 None 表示系统内置（共享），填了表示用户个人添加（私有）。
        """
        root = Path(skills_dir)
        if not root.is_dir():
            return []
        imported: list[str] = []
        for sub in sorted(root.iterdir()):
            md = sub / "SKILL.md"
            if not sub.is_dir() or not md.exists():
                continue
            try:
                text = md.read_text(encoding="utf-8")
            except OSError:
                continue
            meta, body = _parse_frontmatter(text)
            name = meta.get("name") or sub.name
            previous = await self._skills.get(name)
            excluded = _excluded_prefixes(meta)
            files: list[dict[str, Any]] = []
            for p in sorted(sub.rglob("*")):
                if not p.is_file() or p == md:
                    continue
                rel = p.relative_to(sub).as_posix()
                if excluded and rel.startswith(excluded):
                    continue
                key = self.object_key(name, rel)
                data = p.read_bytes()
                await self._objects.put(key, _one_chunk(data),
                                        content_type=mimetypes.guess_type(rel)[0] or "",
                                        size=len(data))
                files.append({"relpath": rel, "object_key": key, "bytes": len(data)})
            await self._skills.upsert(name, body,
                                      description=meta.get("description", ""),
                                      frontmatter=meta, files=files,
                                      owner_user_id=owner_user_id)
            # 附件生命周期随 skill_files（spec §4）：新清单没沿用的旧对象要清掉
            keep = {f["relpath"] for f in files}
            for stale in (previous or {}).get("files") or []:
                if stale["relpath"] not in keep:
                    await self._objects.delete(stale["object_key"])
            imported.append(name)
        # 包里带的 `.tsx` → 可 import 的模板。放在**全部技能都落库之后**：回调要读
        # `skill.files`，而附件清单是上一行 upsert 才写进去的。回调抛错只打一行日志。
        self.last_import_report = {}
        if self.on_imported is not None and imported:
            try:
                got = await self.on_imported(imported, owner_user_id)
                if isinstance(got, dict):
                    self.last_import_report = got
            except Exception as exc:  # noqa: BLE001 - 组件登记失败不许拦导入
                print(f"[skills] 组件登记失败（技能本身已可用）：{str(exc)[:300]}")
        # 系统内置退役技能只按**显式清单**删除，不做“库里有但盘上没有”的全库差集：
        # 用户技能和运行期生成的 style_* 本来就不在导入目录里，全库差集会误删。
        # 旧 `examples/retired/*/SKILL.md` 继续兼容，并合并进同一份退役名单。
        if owner_user_id is None:
            for name in self.retired_builtin_names(root):
                row = await self._skills.get(name)
                if row is None or row.get("owner_user_id") is not None:
                    continue
                # 必须走统一 drop：skills 行、skill_files 行与 MinIO 附件一起清理。
                await self.drop(name)
        return imported

    @staticmethod
    def retired_builtin_names(skills_dir: str | Path) -> set[str]:
        """读取显式退役清单，并兼容旧 `examples/retired/*/SKILL.md`。"""
        root = Path(skills_dir)
        names: set[str] = set()
        manifest = root.parent / "retired_skills.json"
        if manifest.is_file():
            try:
                raw = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"退役技能清单无效：{manifest}：{exc}") from exc
            rows = raw.get("builtin_skills") if isinstance(raw, Mapping) else raw
            if not isinstance(rows, (list, tuple)):
                raise ValueError(
                    f"退役技能清单必须是数组或包含 builtin_skills 数组：{manifest}")
            names.update(str(name).strip() for name in rows if str(name).strip())
        retired = root.parent / "retired"
        if retired.is_dir():
            for sub in sorted(retired.iterdir()):
                md = sub / "SKILL.md"
                if not sub.is_dir() or not md.exists():
                    continue
                meta, _body = _parse_frontmatter(
                    md.read_text(encoding="utf-8", errors="ignore"))
                name = str(meta.get("name") or sub.name).strip()
                if name:
                    names.add(name)
        return names

    async def import_zip(self, filename: str, data: bytes,
                         *, max_bytes: int = 40 * 1024 * 1024,
                         owner_user_id: str | None = None) -> list[str]:
        """上传技能包（zip）→ 解到临时目录 → 走同一份 sync_from_dir（幂等覆盖）。

        包形状两种都收：根上直接 SKILL.md，或若干顶层目录各含 SKILL.md。
        安装面做三道防线：大小上限、条目数上限、zip-slip（压缩包内路径越界）拒收。
        返回导入的技能名清单。
        owner_user_id 填了归属本人（私有），None 表示系统内置（共享）。
        """
        if not (filename or "").lower().endswith(".zip"):
            raise ValueError("技能包必须是 .zip 文件")
        if not data:
            raise ValueError("技能包内容为空")
        if len(data) > max_bytes:
            raise ValueError(f"技能包过大（{len(data)} 字节 > 上限 {max_bytes}）")
        with tempfile.TemporaryDirectory(prefix="skill_upload_") as td:
            root = Path(td)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                members = zf.namelist()
                # 上限按**真实社区技能包**定：video-shotcraft 的正文+配方卡就有
                # 1013 个文本文件、huashu 369 个，七套一起拖是 1630 个。原来的 500 条
                # 会把这类包判成「条目过多」，可它们恰恰是用户最想拖进来的那种。
                # 40 MB / 2000 条仍然远小于一个视频素材库，防的是误拖整个工程目录
                # （一个前端工程轻松上万条），不是拦常规技能包或一次装几套。
                if len(members) > 2000:
                    raise ValueError(
                        f"压缩包条目过多（{len(members)} > 2000）——只拖技能文件夹，"
                        "别拖整个源码仓库或素材库")
                root_resolved = str(root.resolve())
                for m in members:
                    target = (root / m).resolve()
                    if not str(target).startswith(root_resolved):
                        raise ValueError(f"压缩包路径越界，拒收：{m}")
                zf.extractall(root)
            if (root / "SKILL.md").is_file():
                # 根上直接 SKILL.md 的形状：包进一个子目录，统一交给 sync_from_dir
                sub = root / "_packaged"
                sub.mkdir()
                for p in list(root.iterdir()):
                    if p != sub:
                        shutil.move(str(p), str(sub / p.name))
            return await self.sync_from_dir(root, owner_user_id=owner_user_id)

    async def drop(self, name: str) -> int:
        """删技能：删行的同时清掉它的附件对象，否则对象成为永不被引用的孤儿字节。

        原来只调 storage.skills.drop()——行没了、skill_files 关联表清了，但附件字节
        还留在 MinIO（README §6）。对象删除按 delete_material 的「删不掉不阻断」口径
        走 best-effort：单个对象失败只告警，既不把技能行留下（行没了就不会再被引用），
        也不把异常抛出 drop 之外；行删除才是这次操作的确定性结果。
        """
        row = await self._skills.get(name)
        for f in (row or {}).get("files") or []:
            key = f.get("object_key")
            if not key:
                continue
            try:
                await self._objects.delete(key)
            except Exception as exc:  # noqa: BLE001 - 对象删不掉不阻断删行
                logger.warning("技能 %s 的附件对象删除失败（%s）：%s", name, key, exc)
        return await self._skills.drop(name)

    def _check(self, requires: list[str]) -> tuple[bool, str]:
        for token in requires:
            ok, desc = self._checker(token)
            if not ok:
                return False, f"缺少依赖 {desc}"
        return True, ""


class SkillManifestContextSource:
    """ContextSource：注入轻量技能清单；always 技能附完整正文。"""

    name = "skills"
    # 账面（§5.7 第①条）自报：清单每轮无条件发（无技能才返 None），
    # 读它的是 load_skill——清单上的名字就是能被按需拉取的技能。
    ledger_kind = "always"
    ledger_referenced_by = ("load_skill", "find_skill")

    def __init__(self, loader: SkillLoader) -> None:
        self._loader = loader

    async def render(self, query: str, *, user_id: str | None = None) -> str | None:  # noqa: ARG002 (query 预留给未来匹配)
        skills = await self._loader.discover(user_id)
        # 风格包不进清单。它们不是模型该自己发现、按需拉取的过程技能，而是用户在前端
        # 选中的视觉数据，由 plan_motion 按名注入（`style_skill`）。放进常驻清单的代价
        # 是**每沉淀一套风格就永久多占一份预算**：真机 2026-10-19 沉完「人影风格」后
        # `<skills>` 从 3,156 B 涨到 3,878 B，直接顶穿闸㉓，用户连一句话都发不出去。
        # 用户沉淀得越多、堵得越死，这条清单迟早会被用户的正常使用撑爆。
        skills = [s for s in skills if s.kind != "style"]
        if not skills:
            return None
        # always 的排前面：它们本来就要附正文，清单里先出现，读起来是同一件事。
        # 排序键只看 (always, name)，与数据库返回顺序无关，所以清单是**确定的**——
        # 这一块每轮都在提示词最前面，顺序一漂就把前缀缓存整段作废。
        skills.sort(key=lambda s: (not s.always, s.name))
        # 装得多了只常驻前若干份：清单有结构上限（`_CATALOG_MAX_BYTES`），放不下的
        # 不硬塞，改由 `find_skill` 搜。这样清单长度**不随用户装了多少份往上漂**。
        listed: list[str] = []
        used = 0
        for s in skills:
            block = s.manifest_lines()
            size = len(block.encode("utf-8"))
            if listed and used + size > _CATALOG_MAX_BYTES:
                continue
            listed.append(block)
            used += size
        hidden = len(skills) - len(listed)
        manifest = "<skills>\n" + "\n".join(listed)
        if hidden:
            manifest += (
                "\n  <skills_not_listed count=\"%d\">还有 %d 个技能没有列在这里"
                "（清单有长度上限）。要看有没有对得上这次任务的，用 find_skill 按需求搜"
                "——名字、说明、正文都能搜到；搜到之后照常用 load_skill 取正文。"
                "</skills_not_listed>" % (hidden, hidden))
        manifest += "\n</skills>"
        sections = [manifest]

        # 常驻：always 且可用 → 附正文。
        #
        # 2026-10-20：声明过 `sections:` 的技能按**声明集**装配，而不是整份正文。
        # 真机上规划模型每轮都背着十多万字的流程技能，用户那几十个字的诉求在里面
        # 不到千分之一，输出自然收敛成手册里的默认样子（「总是走模板」的根）。声明集
        # 之外的大块（写码手册、画面目录）留给写手按标题取，不再进规划上下文。
        # 没声明 `sections:` 的技能原样注入——这一层对它们是纯增益。
        for s in skills:
            if s.always and s.available and s.body:
                body = s.assemble(s.declared_sections) if s.declared_sections else s.body
                sections.append(
                    f'<skill_instructions name="{s.name}">\n{body}\n</skill_instructions>'
                )
        return "\n\n".join(sections)


#: 正文超过这个体量就在末尾附一句「共几行、怎么续读」。取值在闸的截断线
#: （`compress.DEFAULT_RESULT_MAX_BYTES`，60 KB）**之下**：等回执说「中间被省掉」
#: 才告诉它怎么取，模型已经先撞上那面墙、已经开始了那串找不回来的尝试。
_PAGING_NOTE_BYTES = 8_000

#: 章节目录最多列几行标题。真机那份技能 44 个小节全列约 1.2 KB——它进的是闸的**尾巴**
#: 那 28%（约 6.7 KB），列得下；但这个数不该随技能变大而无限长，超出的按行号往后取即可。
_OUTLINE_MAX_ROWS = 48

#: 「无附件 xxx」那条错误里最多列几个在案附件。上百个全列是十几 KB 的一团路径，
#: 而模型此刻只想知道「我写的名字错在哪」——完整清单在整份加载时已经给过。
_MISSING_LIST_MAX = 12

#: 小于这个行数的窗口按「小窗口」处理：**替模型放大到 `_PAGE_STEP_LINES` 行**。
#: 真机 2026-10-18 run `31af0aeaeda8`：模型写 ``limit=1``，页脚就回它「接着读
#: offset+1」，于是 397 行的 `pipeline.md` 被一行一行翻了 200 轮。工具是唯一知道
#: 这一份多大的地方——小窗口在这里聚合，页脚再如实写明「已按 100 行给你」。
_PAGE_MIN_LINES = 60

#: 小窗口被放大到的页宽（行）。100 行约 4~6 KB，远在单条结果 60 KB 的闸之下。
_PAGE_STEP_LINES = 100

#: 正文（SKILL.md）超过这个字节数时，**不带参数的整份加载只给索引**：附件清单 +
#: 带行号的章节目录 + 分段目录，正文本身不附。真机 run `9ff287ee91ab`：1422 行、
#: 60 KB 的正文一次回给模型，占了半份上下文预算；模型随后按 offset 顺读了 32 个
#: 窗口才撞上窗口上限，全程没交计划。分段键和行号本来就在标题里摆着——把目录
#: 先给它，正文按节取，比让它自己翻便宜得多。
#:
#: 附件不走这条阈值：附件没有 section 标记，offset/limit 就是它唯一的导航。
_WHOLE_BODY_MAX_BYTES = 24_000

#: 同一份正文**允许分页几次**（2026-10-24 加）。
#:
#: 真机：模型拿 `offset=555/675/905/985/344/474/1105/1225/1335/1435` 把一份
#: 1422 行的手册**从头顺读了一遍**——分段目录第一次加载时就摆在它面前，它没用。
#: 一次顺读 ≈ 8~10 枪、几十 KB，用户看到的是「一直在重复加载技能」。
#: 超过这个次数就直接回分段目录，逼它按节取。
_MAX_BODY_PAGES = 3

#: 大正文整份加载只回索引时，回执里必有这一句。`agent.py` 的正文窗口闸据此判断
#: 「这一枪到底把正文发出去没有」——只有真发出去的页才算「本 run 已经给过」。
#: 真机 run `a1f66c02f3c9` 死在把「只给了目录」记成「1 行起整份已给过」上：之后
#: 每次按行取正文都被判成重复，模型连打 6 枪同一调用，整条 run 按原地打转停下。
INDEX_ONLY_NOTE = "这次只给了上面的目录，正文没有随附"

#: 小附件（≤40 KB）的 offset 写到末尾之外时，不把一句「越界」当结果：整份给它，
#: 同时在回执里如实说明越界。真机 2026-10-17 run 639a8d0c0c8f 的三份 demo 就是这样：
#: 模型要第 2 行、文件只有 1 行，只回一句错误等于把唯一的内容挡在外面。
#: **只兜「越界」这一种错**；窗口合法时照模型给的行号真分页。
_WHOLE_ATTACHMENT_BYTES = 40_000

def _excluded_prefixes(meta: Mapping[str, Any]) -> tuple[str, ...]:
    """frontmatter 的 ``exclude: demos/, shots/`` → 导入时跳过的相对路径前缀。

    2026-10-18 用户决定：图形科普片**不要 demo**，镜头代码全部由模型自己写。demo 与卡库
    文件留在磁盘上（不删，想对比或恢复只要删掉这一行 frontmatter），但不再登记成附件——
    附件清单里没有它们，模型就既看不到也读不到，不会再一份份去翻（真机一条 run 读了 53 份
    demo、还编出两个不存在的名字卡死在上面）。
    """
    raw = meta.get("exclude") if isinstance(meta, Mapping) else None
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    return tuple(p.strip().lstrip("/") for p in items if str(p).strip())


def _nearest_attachments(names: list[str], rel: str, limit: int = _MISSING_LIST_MAX) -> list[str]:
    """一个读不到的附件名 → 离它最近、真实存在的那几份（同目录 > 同类别的卡目录）。

    `demos/<类别>/<卡名>/<文件>` 是卡库的固定形状：同目录有别的文件，多半是拼错了文件名；
    同目录一份都没有，多半是卡名也是编的，那就给同类别下有哪些卡。都对不上返回空，
    调用方退回老的「在案附件前几个」。
    """
    want = rel.strip().lstrip("/")
    if not want.startswith("demos/") and "/" in want:
        want = f"demos/{want}"
    parts = want.split("/")
    if len(parts) >= 3:
        folder = "/".join(parts[:-1]) + "/"
        same_dir = [n for n in names if n.startswith(folder)]
        if same_dir:
            return same_dir[:limit]
    if len(parts) >= 2:
        category = "/".join(parts[:2]) + "/"
        cards = sorted({"/".join(n.split("/")[:3]) + "/" for n in names
                        if n.startswith(category) and n.count("/") >= 3})
        if cards:
            return cards[:limit]
    return []


#: 一个目录下附件数达到这么多，清单里就折叠成「目录 / 件数 / 索引在哪」一行。
_BULK_MIN = 8

#: 折叠那一行要指出的索引附件名：这几批同族文件各自带一份完整清单。
_INDEX_NAMES = ("INDEX.md", "MANIFEST.json", "README.md")

#: 附件清单最多列几行。真机那份技能 290 个附件逐个列是 17.6 KB——比闸的头窗口还大，
#: 会把同一份回复里排在后面的正文与章节目录整个挤出窗口。折叠之后是十几行。
_MANIFEST_MAX_EXACT = 20


class LoadSkillTool(Tool):
    """按需加载：命中技能后拉取其完整正文，或按相对路径拉某个附件，都可按行分页。

    **为什么非得分页不可**（真机实测，14 镜「薄肌理论」那条 run）：这份技能的
    ``SKILL.md`` 有 42 KB，进链前会被 `compress.ToolResultGate` 按字节切掉中间一段
    （那条回执只说「中间被省掉，请用更窄的参数重取」）。而技能正文**只有这一条取值
    的路**：它不在会话工作区里（模型去 `read_file skills/…/SKILL.md` 撞「文件不存在」，
    又去 检索 那个目录撞「检索起点不存在」），也没有「换关键词」这一说。于是模型只能
    抱着那句「中间被省掉」把同一份技能反复加载（每次切点还一样），十几次调用全烧在
    找回那段上——**回执给了它一条走不通的路**。

    所以分页做在工具这一侧，按**行**切：offset 是 1 起始的行号，页脚直接写出「共 N 行、
    下一句该怎么写」。上面那道字节闸不用撤——它拦别的大结果仍然对，只是从这里出去的
    正文不再是「切在哪一行看运气」。

    **分页之后紧接着暴露的第二处**（同一条 run 修完重跑）：模型翻得动，就一路翻下去
    ——674 行顺读了 11 页，又回头重取其中 9 页，**四十几轮工具调用一个计划都没交出来**。
    它缺的不是「怎么续读」，是**「这一节在第几行」**与**「哪几行已经看过了」**：它明确
    知道自己要闸⑦ 通道表 / ㉑ 动效锚定 / ⑯ 主体具名 / 数据镜 / 节点参数，却只能按 120 行一段
    顺读，读完凭印象回头猜（offset 240 / 359 / 478 / 597 全是猜的，真值在 335 / 631 /
    481 / 596）。所以：

    - 整份给出时附一份**带行号的章节目录**（``_outline``）——那一份文档里唯一查不到的
      事实，就在标题里摆着；
    - 页脚写全三件事（``_page``）：这一页从哪一节开始、接着读的 offset 是几、**到底了
      没有**——有「这是最后一页」这个确定信号，回头重取就没有理由。
    """

    def __init__(self, loader: SkillLoader) -> None:
        self._loader = loader

    @property
    def name(self) -> str:
        return "load_skill"

    @property
    def display_name(self) -> str:
        return "加载技能"

    @property
    def description(self) -> str:
        return (
            "按名称加载技能的完整说明。缺省返回 SKILL.md **整份**正文（其中「另分了几块」"
            "的块也在里面，末尾附分段目录与附件清单）；只想要其中一块就传 section"
            "（分段键，比读整份省得多）；"
            "传 path（如 references/x.md、scripts/y.py）返回该附件内容；"
            "正文与附件都可以用 offset（1 起始的行号）与 limit（行数）分页续读——"
            f"**一次取一大段**（limit≈{_PAGE_STEP_LINES} 行；更小的窗口会按 {_PAGE_STEP_LINES} 行返回），"
            "**别一行一行取**。**整份就不带 offset/limit**，那是最省事的一条路；"
            f"正文超过 {_WHOLE_BODY_MAX_BYTES} 字节时整份加载只给目录"
            "（附件清单 + 章节目录 + 分段键），正文按 section 或 offset/limit 取。"
            "回执末尾会写明共有多少行。"
            "长正文在**整份给出时**还附一份带行号的章节目录，"
            "要哪一节直接按那个行号取那一节——**别从头顺读**。"
            "附件来自对象存储，只认技能登记过的相对路径，不接受任意文件路径"
            "——技能文件不在会话工作区里，用 read_file / grep 找不到它们。"
            "**读材料是为了开工，不是为了读全**：同一段本 run 已经给过、回执还在"
            "上下文里时，再取只会回一句指针；整条 run 的 load_skill 次数有软线提醒"
            "与硬线上限——读到能开工就停，用读到的内容去动作（该出计划就出计划，"
            "该写码就写码）；还缺哪一块就用 section= 单取那一块。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "技能名称（来自 <skills> 清单）"},
                "section": {"type": "string",
                            "description": "可选：只取正文里的一个分段块（键名见整份加载时"
                                           "给的分段目录），比读整份省得多"},
                "path": {"type": "string",
                         "description": "可选：技能目录内附件的相对路径；缺省取正文"},
                "offset": {"type": "integer",
                           "description": "可选：起始行号（1 起始）；与 limit 一起分页续读"},
                "limit": {"type": "integer", "description": "可选：读取行数；缺省整份"},
            },
            "required": ["name"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, name: str, path: str | None = None,
                      offset: int | None = None, limit: int | None = None,
                      section: str | None = None) -> str:
        skill = await self._loader.get(name)
        if skill is None:
            return f"Error: 未找到技能 {name}"
        if not skill.available:
            return f"Error: 技能 {name} 不可用（{skill.unavailable_reason}）"
        # 记下「这条 run 真读过哪份技能」：工具面据此摘掉结构性岔路（见
        # `agent._motion_task` 与 `RunState.skills_loaded`）。尽力而为——记不上
        # 只影响下一轮的工具裁剪，不该让一次读取失败。
        try:
            from .hooks import _current_hook_ctx
            ctx = _current_hook_ctx.get()
            st = getattr(ctx, "state", None) if ctx is not None else None
            if st is not None and str(name) not in st.skills_loaded:
                st.skills_loaded.append(str(name))
        except Exception:  # noqa: BLE001 - 记账失败不打断读取
            pass
        rel = (path or "").strip().lstrip("/")
        if rel:
            return await self._read_file(skill, rel, offset=offset, limit=limit)
        if not skill.body:
            return f"技能 {name} 无正文内容。location={skill.location}"
        if str(section or "").strip():
            return self._read_section(skill, str(section).strip())
        head = f"[skill:{name} location={skill.location}]"
        # 清单里只给了**一句话摘要**；整段 description 在这里补齐。把它放在正文之前
        # 而不是省掉：外部技能的 description 往往就是「什么时候该用这份技能」的说明，
        # 清单里截掉的那部分正是模型读完正文要回头核对的东西。
        shown = skill.catalog_summary()
        full = (skill.description or "").strip()
        if full and full != shown:
            head += f"\n说明：{full}"
        if skill.files:
            head += (f"\n附件（{len(skill.files)} 个，用 "
                     f'load_skill(name, path="相对路径") 读取）：\n'
                     + "\n".join(self._attachment_listing(skill.files)))
        # 分页闸：同一份正文顺读超过 `_MAX_BODY_PAGES` 次就改回分段目录。
        # 只拦「按 offset 顺读整本」，`section=` 与读附件都不受影响。
        if offset is not None:
            over = self._page_guard(name, skill)
            if over:
                return over
        body, err = self._page(skill.body, offset, limit)
        if err:
            return err
        if body is None:
            size = len(skill.body.encode("utf-8"))
            if size <= _WHOLE_BODY_MAX_BYTES:
                return (f"{head}{self._outline(skill.body)}"
                        f"{section_directory_line(skill.body, included=True, readers=skill.readers)}"
                        f"\n{SKILL_INDEX_END}"
                        f"\n{skill.body}{self._paging_note(name, skill.body)}")
            # 大正文：只给索引。分段目录必须排在 SKILL_INDEX_END **之前**——折叠闸
            # 只保留分隔行以上的部分，排在正文后面就会被折掉，模型下次只剩行号、
            # 不知道键名，又会开始顺读（见 `_WHOLE_BODY_MAX_BYTES` 的注释）。
            total = len(skill.body.splitlines())
            # 2026-10-24：把 `readers:` 真的用起来。标 `writer` 的段是**写手自己读的**
            # （系统在 `shot_writer._contract()` 里直接喂给他），规划侧读它们等于把同一份
            # 手册读第二遍——真机就是这样顺读了 10 页、烧掉几十 KB。
            writer_only = [k for k, v in (skill.readers or {}).items()
                           if str(v).strip().lower() == "writer"]
            skip = (f"\n**标 `[写手侧]` 的那几段不用你读**（写手会直接拿到）："
                    f"{'、'.join(writer_only)}。规划阶段你只交每镜 brief。"
                    if writer_only else "")
            return (f"{head}{self._outline(skill.body)}"
                    f"{section_directory_line(skill.body, included=None, readers=skill.readers)}"
                    f"\n{SKILL_INDEX_END}\n"
                    f"（这份正文共 {total} 行、{size} 字节，超过一次整份给的上限 "
                    f"{_WHOLE_BODY_MAX_BYTES} 字节——**{INDEX_ONLY_NOTE}**。"
                    f"要哪一节就按分段目录 load_skill(name, section=键名)。"
                    f"**按 offset 顺读最多 {_MAX_BODY_PAGES} 次**，之后只回目录；"
                    f"不要从头顺读。）{skip}")
        # 分页那头**不重复整份附件清单**（几百字节到 1 KB 的目录，跟着每一页发一遍
        # 就是按页数翻倍）与**整份章节目录**（它在第一次加载时给过）。名字与位置留着
        # ——模型得能对上「这是刚才那份技能的正文切片」。
        return (f"[skill:{name} location={skill.location}]"
                f"{self._outline(skill.body, only_from=offset)}"
                f"\n{SKILL_INDEX_END}\n{body}")

    @staticmethod
    def _page_guard(name: str, skill: "Skill") -> str:
        """数「这份正文被分页了几次」；超过上限就回分段目录。

        计数存在本次 run 的 `extras` 里（与 `_skill_bytes` 同一处），
        拿不到上下文时**放行**——记账失败不该变成新的拦路虎。
        """
        try:
            from .hooks import _current_hook_ctx
            ctx = _current_hook_ctx.get()
            if ctx is None:
                return ""
            counts = ctx.extras.setdefault("_body_pages", {})
            counts[name] = int(counts.get(name, 0)) + 1
            if counts[name] <= _MAX_BODY_PAGES:
                return ""
        except Exception:      # noqa: BLE001 - 记不上就放行
            return ""
        return (f"Error: 你已经把《{name}》的正文分了 {counts[name]} 次按行顺读。"
                f"**别顺读了**——分段目录在第一次加载时就给过，"
                f"要哪一节用 `load_skill(name, section=键名)` 一次取一段。\n"
                f"{section_directory_line(skill.body, included=None)}")

    @staticmethod
    def _read_section(skill: "Skill", section: str) -> str:
        """只取某一块正文（``load_skill(name, section=…)``）。

        为什么单开这一条而不是让 offset/limit 顶着用：分段键**不是行号**，模型无从知道
        `film-knobs` 在第几行（真机那条 run 就是这么按 120 行顺读、读完再猜着回取的）。
        知道键名与知道行号是两件事，工具得能接住前一种。

        键名写错时不猜、不模糊匹配：把**在案的键名**列出来（键名是服务端与技能的约定，
        模型没有别的途径查得到），它照着改一个词就行——与附件路径那条错误同一形状。

        **标 ``readers: writer`` 的段直接不给**（2026-10-24）。这条以前只是索引里的一句
        提示（「标 `[写手侧]` 的那几段不用你读」），模型照读不误：真机那条 run 把 9 段
        从头读到尾——其中 6 段是写手侧的，写手在 ``shot_writer._contract()`` 里本来就会
        拿到同一份正文，规划侧读它等于把手册读第二遍。读完还不算完，它又重读一轮，
        被「同参重复」那道闸判成逐字相同，整条 run 停在规划轮里出不来。
        契约里既然写了归属，就该按归属拦：**提示管不住的那种模型，只有硬线拦得住**
        （同 `_shot_card_gate` 的硬线）。回执里把「规划侧该读哪几段」一次说清，
        它照着换键名就行，不必再试。
        """
        key = str(section or "").strip()
        readers = getattr(skill, "readers", None) or {}
        role = str(readers.get(key) or "").strip().lower()
        if role == "writer":
            planner_keys = [f"`{n}`" for n, _title, _size in section_catalog(skill.body)
                            if str(readers.get(n) or "").strip().lower() != "writer"]
            return (
                f"Error: 「{key}」是**写手侧**的段（readers: writer），规划阶段不给你。\n"
                f"写手在逐镜写代码时会把这一块直接拿到手，你读它等于把同一份手册读第二遍——"
                f"省下的这些字节换你去把每镜 brief 写完、交计划。\n"
                f"规划侧可读的段：{'、'.join(planner_keys) if planner_keys else '（这份技能没有）'}。\n"
                f"这一轮该做的是：每镜一句文案 + 一句 brief 写进 spec，然后 submit_plan。")
        text = section_text(skill.body, section)
        if text is None:
            names = [f"`{name}`" for name, _title, _size in section_catalog(skill.body)]
            if not names:
                return (f"Error: 技能 {skill.name} 的正文没有分段标记，"
                        f"没有 section 可点名——按整份或按 offset/limit 取。")
            return (f"Error: 技能 {skill.name} 没有 section「{section}」。"
                    f"在案的键名：{'、'.join(names[:_MISSING_LIST_MAX])}"
                    + ("…" if len(names) > _MISSING_LIST_MAX else "")
                    + "（键名见整份加载时给的分段目录）。")
        return (f"[skill:{skill.name} location={skill.location} section={section}]"
                f"\n{text}\n\n（这只是其中一块，共 {len(text.encode('utf-8'))} 字节；"
                f"要别的块照分段目录换 section 键名，不要整份重读。）")

    @staticmethod
    def _page(text: str, offset: int | None, limit: int | None) -> tuple[str | None, str]:
        """按行切片 → ``(正文, 错误)``。没给 offset/limit 就是 ``(None, "")``，
        调用方照原样给整份：**只在真的在分页时改变输出形状**，不传参数的老路径一字不动。

        越界不夹取而是回一句人话错误（与 `read_file` 同一形状）：夹取会让模型以为
        「后面没有了」，而它其实只是把行号写错了。

        页脚三件事：**这一页在哪一节**、**接着读的 offset 是几**、**到底了没有**。
        真机实测（14 镜「薄肌理论」那条 run）：这三件都没有时，模型读了 674 行里的
        11 页、又回头重取其中 9 页——它没有一个能确认「哪几行已经看过了」的办法。

        **小窗口聚合成大段**（真机 2026-10-18 run `31af0aeaeda8`）：模型写
        ``limit=1`` 时，页脚「接着读用 offset=166」就是在教它一行一行往下磨——
        397 行翻了 200 轮。分页是「少给一点」，不是「一次只给一行」；小于
        `_PAGE_MIN_LINES` 的窗口按 `_PAGE_STEP_LINES` 行给，并在页脚**如实写明**
        （不是静默改行为），下一枪的 offset 才会真的往前走。
        """
        if not offset and not limit:
            return None, ""
        lines = text.splitlines()
        start = max(1, int(offset or 1))
        if start > len(lines):
            return None, f"Error: offset {start} 超出末尾（全文共 {len(lines)} 行）"
        requested = int(limit) if limit else 0
        enlarged = 0 < requested < _PAGE_MIN_LINES
        if enlarged:
            limit = _PAGE_STEP_LINES
        end = len(lines) if not limit else min(len(lines), start + max(1, int(limit)) - 1)
        chunk = "\n".join(lines[start - 1:end])
        where = LoadSkillTool._heading_at(lines, start)
        where = f"——从「{where}」这一节开始" if where else ""
        if end >= len(lines):
            rest = "**到底了**"
        elif enlarged:
            rest = (f"你要的窗口太小（limit={requested}），已按 {_PAGE_STEP_LINES} 行给你；"
                    f"接着读用 offset={end + 1}（一次取一大段；"
                    f"整份就不带 offset/limit）")
        else:
            rest = f"接着读用 offset={end + 1}"
        return f"{chunk}\n\n（第 {start}–{end} 行，共 {len(lines)} 行{where}；{rest}）", ""

    @staticmethod
    def _attachment_listing(files: Sequence[Mapping[str, Any]]) -> list[str]:
        """附件清单：**小目录逐个列，大目录折叠成一行**。

        为什么非要折叠（真机实测，14 镜「薄肌理论」那条 run）：这份技能有 **290 个附件**，
        逐个列出来是 **17.6 KB**——比单条工具结果 24 KB 的闸的头窗口（约 17.3 KB）还大。
        后果不是「清单难看」，是**它把同一份回复里排在它后面的东西整个挤出窗口**：章节目录
        （1.2 KB）刚好落在切点之外，模型一个字都没看到。清单本身也在中途被切断——真机那次
        模型就是拿这半截清单去猜路径的。

        折叠的判据只用**目录 + 件数**，不认技能内容：一个目录下件数不多就照原样列（模型
        要按 path 取值，名字得是真的）；件数多说明那是一批同族文件，给「目录 / 件数 /
        哪一份是它的索引」就够——真机这两批各有一份现成的索引附件（``shots/INDEX.md``
        与 ``demos/MANIFEST.json``），完整相对路径本来就在里面。
        """
        rows = [str(f.get("relpath") or "") for f in files]
        size = {str(f.get("relpath") or ""): f.get("bytes", 0) for f in files}
        groups: dict[str, list[str]] = {}
        for rel in rows:
            groups.setdefault(rel.split("/", 1)[0] if "/" in rel else "", []).append(rel)
        out: list[str] = []
        # 根目录上的先列（pipeline.md / sound-design.md 这类是模型真会点名的）
        for name in sorted(groups, key=lambda k: (k != "", k)):
            members = sorted(groups[name])
            if not name or len(members) < _BULK_MIN:
                out.extend(f"  - {rel}（{size.get(rel, 0)} 字节）" for rel in members)
                continue
            index = next((rel for rel in members
                          if rel.rsplit("/", 1)[-1] in _INDEX_NAMES), "")
            if index:
                out.append(f"  - {name}/：{len(members)} 个文件，完整相对路径见 {index}")
            else:
                out.append(f"  - {name}/：{len(members)} 个文件，如 "
                           + "、".join(members[:3]) + " …")
        if len(out) > _MANIFEST_MAX_EXACT:
            rest = len(out) - _MANIFEST_MAX_EXACT
            out = out[:_MANIFEST_MAX_EXACT] + [f"  …（另有 {rest} 项未列出）"]
        return out

    @staticmethod
    def _heading_at(lines: list[str], lineno: int) -> str:
        """第 ``lineno`` 行往上最近的那个标题（没有就给空串）。"""
        for i in range(min(lineno, len(lines)), 0, -1):
            line = lines[i - 1]
            if line.startswith("#"):
                return line.lstrip("#").strip()[:40]
        return ""

    @staticmethod
    def _outline(text: str, *, only_from: int | None = None) -> str:
        """长正文的**章节目录**：标题 + 行号。短正文不给（几十行加张目录纯属噪音）。

        为什么非给不可（真机实测，14 镜「薄肌理论」那条 run）：这份技能 674 行、44 个小节，
        模型明确知道自己要哪几节（闸⑦ 通道表 / ㉑ 动效锚定 / ⑯ 主体具名 / 数据镜 / 节点参数），
        **却无从知道它们在文件里的哪一行**——于是它按 120 行一段顺读，读完再回头猜着取
        （offset 240 / 359 / 478 / 597 全是猜的，真值在 335 / 631 / 481 / 596），四十几轮
        工具调用一个计划都没交出来。**"要哪一节在哪一行"是这一份文档唯一查不到的事实**，
        而它本来就在标题里摆着。

        ``only_from``：分页调用只在**第一页**附目录——它在整份加载时已经给过一次，每页
        再发一遍就是按页数翻倍。
        """
        if len(text.encode("utf-8")) <= _PAGING_NOTE_BYTES:
            return ""
        if only_from not in (None, 1):
            return ""
        rows = [(i, ln) for i, ln in enumerate(text.splitlines(), start=1)
                if ln.startswith("#")]
        if not rows:
            return ""
        shown = rows[:_OUTLINE_MAX_ROWS]
        body = "\n".join(f"  {i:>4}  {ln.strip()[:52]}" for i, ln in shown)
        more = (f"\n  …还有 {len(rows) - len(shown)} 节（按行号往后取即可）"
                if len(rows) > len(shown) else "")
        return ("\n章节目录（左边是行号：要哪一节就 load_skill(name, offset=那个行号) "
                f"直取那一节，**不要从头顺读**）：\n{body}{more}")

    @staticmethod
    def _paging_note(name: str, text: str) -> str:
        """整份给出时，太长的正文附一句「共几行、怎么续读」。

        阈值取在闸的截断线（60 KB）**之下**：等回执说「中间被省掉」才告诉它怎么取，
        模型已经先撞上那面墙了。行数写出来，它才知道该从第几行接着要。
        """
        if len(text.encode("utf-8")) <= _PAGING_NOTE_BYTES:
            return ""
        total = len(text.splitlines())
        return (f"\n\n（这份正文共 {total} 行；太长读不完时用 "
                f'load_skill(name="{name}", offset=行号, limit=行数) '
                f"一次取一大段（≈{_PAGE_STEP_LINES} 行）——**别一行一行取**；"
                f"最省事的是整份一次取回：整份就不带 offset/limit。"
                f"不要追问原文里没有的东西。）")

    async def _read_file(self, skill: Skill, rel: str,
                         *, offset: int | None = None, limit: int | None = None) -> str:
        if rel == "SKILL.md":
            body, err = self._page(skill.body, offset, limit)
            if err:
                return err
            if body is not None:
                return (f"[skill:{skill.name} location={skill.location}]"
                        f"{self._outline(skill.body, only_from=offset)}"
                        f"\n{SKILL_INDEX_END}\n{body}")
            return (f"[skill:{skill.name} location={skill.location}]"
                    f"{self._outline(skill.body)}\n{SKILL_INDEX_END}\n{skill.body}"
                    + self._paging_note(skill.name, skill.body))
        found = self._loader._find_file(skill, rel) if hasattr(self._loader, "_find_file")             else next((f for f in skill.files if f["relpath"] == rel), None)
        if found is not None:
            rel = found["relpath"]          # 按在案的真名读，回执里写的也是真名
        if found is None:
            # 附件清单**只报一小截**：真机实测这份技能有两百多个附件，全倒出来是十几 KB
            # 的一团路径（还多半会被闸从中间切掉），而模型此刻只想知道「我写的那个名字
            # 错在哪」。完整清单本来就在整份加载的那一段里给过。
            names = [f["relpath"] for f in skill.files]
            near = _nearest_attachments(names, rel)
            if near:
                # 2026-10-18 真机 run edd4ddb5808d：模型自己编了两个 demo 名
                # （`type-rhythm-sync/WordSwapOnBeat.tsx` 等，卡库里从来没有），而这里原先
                # 列的是全清单按字母排的前 12 个（全是 `camera/` 下的）——跟它要的那个目录
                # 毫不相干，它找不到台阶下，同一个名字重发了 80 次。所以列**离它最近的**：
                # 同目录里真有的那几份；同目录没有就列同类别下的卡目录。
                return (f"Error: 技能 {skill.name} 里**没有** {rel} 这一份——不是没给你，是卡库里"
                        f"本来就没有这个文件，再读多少次都一样，别再读它。离它最近、真实存在的是："
                        f"{'、'.join(near)}。换成其中一份，或者这一镜不照 demo、直接写代码。")
            head = "、".join(names[:_MISSING_LIST_MAX]) or "（该技能无附件）"
            more = f"…（共 {len(names)} 个）" if len(names) > _MISSING_LIST_MAX else ""
            return (f"Error: 技能 {skill.name} 无附件 {rel}；在案的附件有 {head}{more}。"
                    f"完整清单见整份加载该技能时给的那一节。")
        try:
            data = await self._loader.read_attachment(skill, rel)
        except StorageUnavailable as exc:
            return f"Error: 读取附件 {rel} 失败：{exc}"
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            url = await self._loader.attachment_url(skill, rel)
            return (f"[skill:{skill.name} file={rel}] 非文本附件（{len(data)} 字节），"
                    f"可直接访问的临时链接：{url}")
        if offset or limit:
            # 带窗口就**真按窗口给**，不分大小。2026-10-17 曾把小附件一律整份回
            # （run 639a8d0c0c8f：折叠后按窗口重扫，同一份内容几十个别名）；代价是
            # 模型的取页参数被静默忽略：run `9ff287ee91ab` 对 7~24 KB 的附件连换
            # offset、每次仍从第 1 行开始，同参同结果闸一响就再也拿不到内容，
            # 最后连打 6 轮同样的调用把 run 拖停。现在小窗口仍由 `_page` 聚合到
            # 100 行（不会一行一行磨），但起始行照模型说的走，每次都是新内容。
            body, err = self._page(text, offset, limit)
            if err:
                if len(data) <= _WHOLE_ATTACHMENT_BYTES:
                    return (f"[skill:{skill.name} file={rel}]\n{text}\n\n"
                            f"（{err.removeprefix('Error: ')}；这份附件共 "
                            f"{len(text.splitlines())} 行、{len(data)} 字节，"
                            f"已整份给你——分页只留给更大的文件；别一行一行取。）")
                return err
            if body is not None:
                return f"[skill:{skill.name} file={rel}]\n{body}"
        # 不带参数才是「整份字节原样交给模型」：正文一字不改是这一路的契约
        # （`test_code_forage` ⑥ 拿最大那份 demo 逐字节验的就是这条）。
        return f"[skill:{skill.name} file={rel}]\n{text}"


class FindSkillTool(Tool):
    """按需求搜技能：名字、说明、正文都能搜，返回最相关的几条。

    为什么要有这一条：`<skills>` 清单是**常驻索引**，常驻的东西不能随用户装了多少份
    无限长（见 `_CATALOG_MAX_BYTES`）。装得多了，超出清单的那部分就只能靠搜——用户
    的原话是「找需要的不行吗」。Claude Code / Codex 那一类 agent 也是同一套分工：
    常驻的是核心几份的一行摘要，长尾靠检索，命中之后才取正文。

    检索是**词面**的，不上嵌入模型：查词按空白/标点切，中文长词补两字滑窗
    （中文不写空格，「篝火剪影」要能命中「篝火」和「剪影」）。名字命中权重最高，
    其次中文名、说明，正文最低——正文几万字，一个常用字就能命中任何一份技能，
    权重压得低才不会把「相关」变成「都相关」。
    """

    #: 各字段的权重与「同一词在这里最多算几次」的上限。上限是为了让一份正文里
    #: 出现 50 次「视频」的技能，不至于压过名字里就叫「视频」的那一份。
    _WEIGHT = {"name": 8, "display": 6, "description": 3, "body": 1}
    _CAP = {"name": 2, "display": 2, "description": 3, "body": 2}

    def __init__(self, loader: SkillLoader) -> None:
        self._loader = loader

    @property
    def name(self) -> str:
        return "find_skill"

    @property
    def display_name(self) -> str:
        return "搜索技能"

    @property
    def description(self) -> str:
        return (
            "按需求搜技能：传 query（几个关键词，中文连写也行），返回最相关的几条"
            "——每条给名字、中文名、一句话说明，并标出它是不是风格包 / 导入技能"
            "（那两类是「这一片长什么样」的画面契约，不进 <skills> 清单，只能从这里找到）。"
            "**清单（<skills>）里没列出的技能只能从这里找到**；列在清单里的也可以用它在"
            "多份相似技能里挑。搜到之后照常用 load_skill(name) 取正文；harness 是词面匹配，"
            "**一次给两三个关键词**最准，查不到就换个说法再搜一次，别反复搜同一组词。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "要搜的关键词，空格分隔，如「剪影 年代 转场」"},
                "limit": {"type": "integer",
                          "description": "可选：返回几条，缺省 8，最多 20"},
            },
            "required": ["query"],
        }

    @property
    def read_only(self) -> bool:
        return True

    @staticmethod
    def _terms(query: str) -> list[str]:
        """查词切分：按空白与常见标点切开；含中文且长过 2 字的词补两字滑窗。"""
        parts = re.split(r"[\s,，。、；;：:！!？?（）()\[\]【】<>《》\"'“”‘’/|]+",
                         str(query or ""))
        terms: list[str] = []
        for part in parts:
            t = part.strip().lower()
            if not t:
                continue
            terms.append(t)
            if len(t) > 2 and any("一" <= ch <= "鿿" for ch in t):
                terms.extend(t[i:i + 2] for i in range(len(t) - 1))
        # 去重保序；两字以下的中文单字不进检索（命中率太高、区分度为零）
        seen: set[str] = set()
        out: list[str] = []
        for t in terms:
            if len(t) < 2 or t in seen:
                continue
            seen.add(t)
            out.append(t)
        return out

    @classmethod
    def _score(cls, skill: "Skill", terms: Sequence[str]) -> int:
        fields = {
            "name": (skill.name or "").lower(),
            "display": (skill.display or "").lower(),
            "description": (skill.description or "").lower(),
            "body": (skill.body or "").lower(),
        }
        total = 0
        for term in terms:
            for field_name, text in fields.items():
                if not text:
                    continue
                hits = text.count(term)
                if hits:
                    total += min(hits, cls._CAP[field_name]) * cls._WEIGHT[field_name]
        return total

    async def execute(self, query: str, limit: int = 8) -> str:
        terms = self._terms(query)
        if not terms:
            return ("Error: query 里没有能用来检索的词——给几个关键词，"
                    "如「剪影 年代」「字幕 对齐」「街机 像素」。")
        try:
            n = max(1, min(int(limit or 8), 20))
        except (TypeError, ValueError):
            n = 8
        try:
            user_id = None
            from .identity import current_identity
            ident = current_identity()
            user_id = getattr(ident, "user_id", None) if ident is not None else None
        except Exception:  # noqa: BLE001 - 拿不到身份就按「全部系统技能」搜
            user_id = None
        # 风格包也进来搜：规划轮要自己找到「这一片该用哪套视觉」，而风格包不进常驻
        # `<skills>` 清单（见 `SkillManifestContextSource.render`），检索是它唯一的入口。
        # 代价只是命中的那几条多占几十字节；不搜它就等于这套能力在自然语言入口里不存在。
        skills = list(await self._loader.discover(user_id))
        scored = sorted(
            ((self._score(s, terms), s) for s in skills),
            key=lambda pair: (-pair[0], pair[1].name),
        )
        hits = [(score, s) for score, s in scored if score > 0][:n]
        if not hits:
            names = "、".join(sorted(s.name for s in skills)[:_MISSING_LIST_MAX])
            more = "…" if len(skills) > _MISSING_LIST_MAX else ""
            return (f"没有和「{query}」对得上的技能。在案的技能名：{names}{more}"
                    f"——也可以直接用 load_skill(name) 按名字取。")
        lines = [f"搜「{query}」命中 {len(hits)} 份（按相关度）："]
        contract_hit = False
        for _score, s in hits:
            tags = [s.name]
            if s.display:
                tags.append(s.display)
            # 两类「画面契约」要在一行里就能认出来：风格包讲的是长什么样，用户导入的
            # 技能同理（plan_motion 会把它当 imported 契约注入写手）。它们不是拿来
            # 照着一步步做的流程，取正文只会在规划轮里白占几万字。
            if s.kind == "style":
                tags.append("风格包" if s.owner_user_id is None else "风格包·我的")
                contract_hit = True
            elif s.owner_user_id:
                tags.append("导入技能")
                contract_hit = True
            tags.append("可用" if s.available else f"不可用：{s.unavailable_reason}")
            lines.append(f"- {' · '.join(tags)}\n  {s.catalog_summary()}")
        lines.append("用 load_skill(name) 取正文；只要其中一块就加 section=。")
        if contract_hit:
            # 只对命中的那一轮说：每轮都挂这句，等于把常驻清单又加回来。
            lines.append("标着「风格包 / 导入技能」的条目不用取正文——把名字填进计划的 "
                         "style_skill，执行期会把它整份注入写手。")
            # 2026-10-23：用户导入了一份技能、也有一份同名同类的系统包时，模型挑了系统
            # 那个（真机日志：11 次 find_skill 之后填的是系统包「剪影年轮」）。用户装进来
            # 的东西本来就该赢——但这句话得说出来，不然它只按相关度排序。
            lines.append("同一个需求对上好几份时，**标着「·我的」或「导入技能」的优先**："
                         "那是用户自己装进来的，比系统内置的更贴近他这次要的东西。")
        return "\n".join(lines)


def register_skill_tools(registry, loader: SkillLoader) -> None:
    registry.register(LoadSkillTool(loader))
    # 与 load_skill 成对注册：清单里放不下的技能只有它能找到（见 `FindSkillTool`）。
    registry.register(FindSkillTool(loader))
