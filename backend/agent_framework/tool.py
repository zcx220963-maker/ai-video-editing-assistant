"""工具抽象父类 Tool 与注册中心 ToolRegistry。

对应设计文档「工具注册和执行」章节：子工具继承 Tool 重写 name/description/
parameters/execute；Registry 负责注册、导出 schema、按名执行，并对参数做校验。

并发契约（供 Agent 循环拆执行批次）：
  read_only / exclusive / concurrency_safe  —— 粗粒度门禁；
  reads / writes                            —— 细粒度**状态键**集合，两个调用冲突的
    定义是「写集相交」或「一方的写集撞上另一方的读集」。原来靠「同批里出现了被依赖的
    节点就整体串行」的启发式，说不清两个工具同时写同一份产物会怎样；现在写哪个键是
    显式声明的，同键并发就有确定语义（见 orchestration.Store 的 reducer）。
失败契约：Registry.execute 失败时返回 ``ToolError`` 实例（其字符串形式就是回喂给模型
的文本），调用方按类型判定，不再嗅探 ``startswith("Error")``。
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from typing import Any, Iterable

_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}

# 工具执行失败时追加给 LLM 的提示，引导其换思路重试。
_HINT = "\n\n[Analyze the error above and try a different approach.]"


class ToolError(Exception):
    """工具执行失败。带工具名与原始详情，字符串形式即回喂给模型的文本。

    ``counts_as_failure`` 把两种「失败」分开：

    * ``True``（默认）——真跑坏了（超时、后端报错）。计入连续失败守卫，连着两次就
      让模型停下来别再原地重试。
    * ``False``——**这条错误本身就是可执行的反馈**：模型读着清单改输入再交一次，
      那就是正路，不是原地重试。典型是 ``submit_plan`` 的校验打回。

    混在一起算，守卫会把「改一个字再交一次」判成「工具坏了」，逼模型停下来把锅
    抛给用户——真机实测：规划轮就因此弹出一张「当前这轮没有可用的剪辑执行工具，
    你希望怎么处理？」的选项卡，用户对着它无从下手。
    """

    def __init__(self, tool: str, detail: str, *,
                 counts_as_failure: bool = True) -> None:
        self.tool = tool
        self.detail = detail
        self.counts_as_failure = counts_as_failure
        super().__init__(detail)

    def __str__(self) -> str:
        detail = self.detail if self.detail.startswith("Error") else f"Error: {self.detail}"
        return f"{detail}{_HINT}"


class UnknownToolError(ToolError):
    """注册表里没有这个工具——调用从未发生。

    规划轮里模型试调剪辑节点必然走到这条路：它既不是某个剪辑步骤跑坏了，更不是那一步
    真跑过。进度卡与计划对账都按这个类型把它摘出去，否则一条规划轮会把整会话顶成
    「✂ 剪辑受阻 · 有一步失败」，还把没执行的步骤记成已履行。
    """


def is_tool_error(result: Any) -> bool:
    """一次工具返回值是不是失败——唯一的判定口。"""
    return isinstance(result, ToolError)


def with_hint(text: str) -> str:
    """给失败回执追加「换个思路」提示，**只追加一次**。

    以前 `prepare_call` 拼一遍、`execute` 又拼一遍，同一句提示在回执里出现两次；
    模型看到重复句会当成「上一次没读进去」，于是重试同一个调用（真机烧过预算）。
    """
    return text if _HINT in text else text + _HINT


def validate_params(tool: "Tool", params: dict[str, Any]) -> str | None:
    """JSON Schema 子集的保守校验，返回错误串或 None。

    只做四条能给出**可执行改法**的判据：required（调用方先判）、类型（强转时判）、
    enum、未知键。不做 ``$ref`` / ``oneOf`` / ``pattern``——现有工具的 schema 里没有
    这些，硬校验只会把合法调用挡在门外。

    未知键为什么值得拦：模型自创键名（``file_path`` 写成 ``path``）时，旧实现把多余键
    原样透传给 ``**kwargs``，工具要么抛 TypeError、要么静默忽略，两种都表现为
    「工具没反应」，模型于是换个键名再试，一路把迭代预算烧完。
    """
    schema = tool.parameters or {}
    props: dict[str, Any] = schema.get("properties") or {}
    if not props:
        # schema 没声明属性（``{"type": "object"}``）：这时拦未知键等于什么都不许传。
        return None

    if getattr(tool, "strict_params", True) and schema.get("additionalProperties") is not True:
        unknown = [k for k in params if k not in props and not str(k).startswith("_")]
        if unknown:
            allowed = ", ".join(sorted(props)[:12])
            more = "" if len(props) <= 12 else f" 等 {len(props)} 个"
            return (f"Error: 参数里有多余的键 {unknown}；这个工具只接受 {allowed}{more}。"
                    "去掉多余的键再调一次，别自创键名。")

    for key, spec in props.items():
        if key not in params or not isinstance(spec, dict):
            continue
        enum = spec.get("enum")
        if isinstance(enum, list) and enum and params[key] not in enum:
            return (f"Error: param '{key}' 只能是 {enum} 之一，收到 {params[key]!r}。"
                    f"按其中之一重填后重试。")
    return None


def _keys(values: Iterable[str] | None) -> frozenset[str]:
    return frozenset(v for v in (values or ()) if v)


class Tool(ABC):
    """所有工具的抽象父类。"""

    @property
    @abstractmethod
    def name(self) -> str:
        """工具名称，用于 function call。"""

    @property
    def display_name(self) -> str:
        """面向用户的中文名；空 = 未声明（界面上只能退回机器名）。

        机器名是**键**（Store key、``artifacts.node``、DAG 契约字段），不能改也无需改；
        这一条只是给人看的那一版，出口处由 ``catalog.ToolCatalog`` 统一替换。
        """
        return ""

    @property
    @abstractmethod
    def description(self) -> str:
        """工具功能描述，供 LLM 判断何时调用。"""

    @property
    @abstractmethod
    def parameters(self) -> dict[str, Any]:
        """工具入参的 JSON Schema。"""

    @abstractmethod
    async def execute(self, **kwargs: Any) -> Any:
        """执行工具，返回字符串或内容块列表。"""

    # ---- 并发能力判定（默认保守：不可并发）----

    @property
    def read_only(self) -> bool:
        """是否只读、无副作用。"""
        return False

    @property
    def exclusive(self) -> bool:
        """即便开启并发也需独占执行。"""
        return False

    #: 是否对**未知参数键**做严格校验（R5）。默认 True；只有「schema 是动态拼的、
    #: 无法穷举属性」的工具才该置 False——放宽的代价是模型传错键名时静默丢掉参数，
    #: 表现成「工具没反应」，比报错难查得多。
    strict_params: bool = True

    # ---- 状态键读写集（并发调度的确定依据）----

    @property
    def reads(self) -> frozenset[str]:
        """本工具会读的状态键；空集 = 未声明（按「证明不了独立就不同批」处理）。"""
        return frozenset()

    @property
    def writes(self) -> frozenset[str]:
        """本工具会写的状态键。未声明的写工具一律独占一批（见 ``plan_batches``）。"""
        return frozenset()

    @property
    def concurrency_safe(self) -> bool:
        """是否可与其他工具进同一批 gather。

        两条来路：只读无副作用；或**声明了状态键读写集**——那就不必再退到「写工具一律
        串行」这道粗门禁，``conflicts()`` 会按键精确拆开真正冲突的两个调用。两条都不满足
        （会写又没声明键）的工具独占一批。
        """
        if self.exclusive:
            return False
        return self.read_only or bool(self.writes or self.reads)

    # ---- HITL：执行前是否需要人工审批 ----

    @property
    def requires_approval(self) -> bool:
        """True = 执行前挂起等人工审批（HITL 断点）。

        默认 False：不擅自改变既有流程。需要审批的工具由装配方显式打开——
        工具自声明，或 run_server 的 ``--approve-tools`` 按名覆盖。
        """
        return False

    # ---- 归属：None = 系统工具（所有用户共享）；填了 = 用户个人添加 ----

    owner_user_id: str | None = None

    # ---- 能不能上计划卡 ----
    #
    # 计划卡的步骤白名单原来是「Storyline DAG 契约里的节点」——那套东西是给
    # 「一镜一节点、节点间有依赖」的剪辑链用的。**一次性跑完整条链的原生工具**
    # （`make_short_video` 这种：一句主题进去、一条成片出来）没有 DAG 形状，
    # 但它确实是一个"步骤"，模型会把它写进计划卡。
    #
    # 默认 False：不擅自扩大卡面。只有明确声明 `plan_node = True` 的工具才进白名单，
    # 校验器对它走「无契约工具」那条分支（`tool_kind="tool"`、`requires=[]`），
    # 参数仍按它自己的 `parameters` 逐项核对。
    plan_node: bool = False

    # ---- 成功即收口 ----
    # 一次性完成整条任务的工具（例如零素材短片）成功返回成片后，禁止模型
    # 在同一 run 里继续调重渲/重做工具。Agent 会关闭工具面，只保留文字收尾。
    terminal_on_success: bool = False

    # ---- 缺必填参数时回给模型的话 ----

    def missing_params_error(self, missing: list[str],
                             params: dict[str, Any]) -> str:
        """缺必填项时的报错（``prepare_call`` 用）。

        默认一句通用话；**会写文件、参数又可能很长的工具**要覆盖它：
        真机 2026-10-19 run 里，写手把一整镜 TSX 放进 `content` 却反复漏掉
        `path`，模型连着 6 轮只看到 ``missing required params ['path']``，
        既不知道要补什么形状，也看不出「再交一次一样的还是不会写」，
        最后被无进展守卫停下，用户看到的是「卡死了」。报错本身就是可执行的
        反馈：点名缺哪个键、给一个正确形状、并说明长内容被截断时怎么缩小。
        """
        return f"Error: missing required params {missing}"

    # ---- schema 导出 ----

    def to_schema(self) -> dict[str, Any]:
        """导出 OpenAI function-calling 格式的 schema。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    @staticmethod
    def _resolve_type(t: Any) -> str | None:
        """把 JSON Schema 的联合类型（如 ["string","null"]）解析为首个非 null 类型。"""
        if isinstance(t, list):
            for item in t:
                if item != "null":
                    return item
            return None
        return t


class ToolRegistry:
    """工具注册中心：动态注册、导出 schema、按名执行。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        # HITL：按名覆盖的审批集合（--approve-tools）；工具自声明 requires_approval 也认。
        self._approve: set[str] = set()
        # 「本轮为什么少了某些工具」的一句话说明（例如规划轮按设计挡掉了剪辑节点）。
        # 只影响报错文案，见 _unknown_tool_error。
        self.unknown_tool_hint: str = ""

    def set_approval(self, names: Iterable[str]) -> None:
        """装配期指定「执行前需人工审批」的工具名集合。"""
        self._approve = {n for n in names if n}

    def approvals(self) -> set[str]:
        """这份审批名单的副本。

        为什么要读它：从父注册表构造子工具集时（Agent Team 的常驻子 Agent），
        新注册表拿不到这一份设置，``--approve-tools`` 指定的那道人工断点会在子
        Agent 里**静默消失**——同一台机器上，主 Agent 要批、子 Agent 不用批。
        审批名单是安全属性，做子集时要连同它一起带过去。
        """
        return set(self._approve)

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def _visible(self, tool: Tool, user_id: str | None) -> bool:
        """该工具对指定用户是否可见：系统工具(None)对所有人可见，个人工具仅本人可见。"""
        owner = getattr(tool, "owner_user_id", None)
        return owner is None or owner == user_id

    def get(self, name: str, *, user_id: str | None = None) -> Tool | None:
        tool = self._tools.get(name)
        if tool is not None and not self._visible(tool, user_id):
            return None
        return tool

    def has(self, name: str, *, user_id: str | None = None) -> bool:
        """该工具对指定用户是否**可见**（与 ``get`` / ``get_definitions`` 同一口径）。

        以前只看名字在不在表里：个人工具对别人也 `has` 得 True，于是「查一下有没有」
        和「真去调」给出两个答案。现在两处同源，`user_id=None` 只看见系统工具。
        """
        return self.get(name, user_id=user_id) is not None

    def needs_approval(self, name: str) -> bool:
        """该工具执行前是否要先挂起等人工审批（工具自声明 或 --approve-tools 覆盖）。"""
        tool = self._tools.get(name)
        return bool(tool is not None and (tool.requires_approval or name in self._approve))

    def get_definitions(self, *, user_id: str | None = None) -> list[dict[str, Any]]:
        return [tool.to_schema() for tool in self._tools.values()
                if self._visible(tool, user_id)]

    def displays(self) -> dict[str, str]:
        """{机器名: 中文名}，只收声明了的（未声明的不进表，出口处退回机器名）。"""
        return {t.name: t.display_name for t in self._tools.values() if t.display_name}

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def all_tools(self) -> list[Tool]:
        """已注册的全部工具（只读遍历用；别拿它改注册表）。"""
        return list(self._tools.values())

    def _unknown_tool_error(self, name: str) -> str:
        """调了一个不存在的工具时的报错；能给出「它为什么不在」就说清楚。

        为什么值得单独一条：规划轮会**刻意**把剪辑执行节点挡在门外（那是设计，
        不是故障）。原先只回一句 ``tool '<中文名>' not found``，模型看不出这是
        「本轮按设计不给你」，于是转而去问用户「工具不可用，你希望怎么处理？」——
        真机实测它就卡在这里问了一轮。这里把「本轮按设计不提供」和「这个名字根本
        不存在」分开说，模型就知道该走 submit_plan 而不是来问用户。
        """
        hint = self.unknown_tool_hint
        if hint:
            return (f"Error: 本轮不提供「{name}」。{hint}")
        return f"Error: tool '{name}' not found"

    def prepare_call(
        self, name: str, params: dict[str, Any]
    ) -> tuple[Tool | None, dict[str, Any], str | None]:
        """解析并校验一次调用。返回 (tool, casted_params, error)。"""
        tool = self._tools.get(name)
        if tool is None:
            return None, params, self._unknown_tool_error(name)

        schema = tool.parameters or {}
        props: dict[str, Any] = schema.get("properties", {})
        required: list[str] = schema.get("required", [])

        missing = [k for k in required if k not in params]
        if missing:
            if list(params) == ["_raw"]:
                # 整串参数没解析成对象（坏法清单见 llm_openai._parse_tool_args）。
                # 这里必须说真话：报「缺 plans」是在指错方向——模型交的就是 plans，
                # 只是串没闭合。真机它因此连吃两次同一个错，还因为每次参数字节不同
                # 绕开了同参熔断，一路把规划轮的迭代预算烧到上限。
                return (tool, params,
                        "Error: 这次调用的参数**整串不是合法 JSON 对象**"
                        f"（原文 {len(str(params['_raw']))} 字符，四种保守修复都没救回来）。"
                        "不是你没填必填项——别换键名重试。请缩小单次提交的体积"
                        "（只交一个方案、去掉可选开关）后再交一次。")
            return tool, params, tool.missing_params_error(missing, params)

        problem = validate_params(tool, params)
        if problem:
            return tool, params, problem

        casted: dict[str, Any] = {}
        for key, value in params.items():
            spec = props.get(key)
            if spec is None:
                casted[key] = value
                continue
            expected = Tool._resolve_type(spec.get("type"))
            if expected == "number":
                # JSON Schema number accepts numeric int/float values only. Do not
                # use the (int, float) tuple as a constructor or coerce strings.
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return (
                        tool,
                        params,
                        f"Error: param '{key}' expected number, got {value!r}",
                    )
                casted[key] = value
                continue
            py_type = _TYPE_MAP.get(expected or "")
            if py_type and not isinstance(value, py_type):
                try:
                    casted[key] = py_type(value)
                except (TypeError, ValueError):
                    return (
                        tool,
                        params,
                        f"Error: param '{key}' expected {expected}, got {value!r}",
                    )
            else:
                casted[key] = value
        return tool, casted, None

    async def execute(self, name: str, params: dict[str, Any]) -> Any:
        """执行一次工具调用。失败一律返回 ``ToolError``：它是失败信号的唯一类型。"""
        tool, params, error = self.prepare_call(name, params)
        if error:
            # 「工具不存在」与「参数不对」都算失败，但只有前者意味着调用从未发生。
            # 不再在这里拼 `_HINT`：`ToolError.__str__` 已经追加一次，
            # 两边都拼会让模型看到两遍同一句提示（真机会当成「上次没读进去」而重试）。
            return (UnknownToolError(name, error) if tool is None
                    else ToolError(name, error))
        assert tool is not None  # guarded by prepare_call()
        # 最后一道硬门：咨询/说明轮即使因某条恢复路径误把写工具装进注册表，
        # 真正执行前仍会在这里被拒。工具面过滤是优化，这道门才是安全边界。
        from .intent_router import intent_allows_tool
        from .inquiry_policy import current_inquiry_policy
        allowed, reason = intent_allows_tool(name)
        if not allowed:
            return ToolError(name, f"Error: {reason}", counts_as_failure=False)
        if current_inquiry_policy().read_only and not tool.read_only:
            return ToolError(
                name,
                "本轮是咨询/说明请求，禁止执行有副作用的工具；"
                "请直接回答用户的问题。",
                counts_as_failure=False,
            )
        try:
            result = tool.execute(**params)
            if inspect.isawaitable(result):
                result = await result
        except ToolError as e:          # 工具自己判定的失败：原样回喂，不再套一层
            return e
        except Exception as e:  # noqa: BLE001 - 工具异常需回喂给 LLM
            return ToolError(name, f"Error executing {name}: {e}")
        if result is None:
            return ToolError(name, f"Error executing {name}: 工具返回空值")
        if isinstance(result, str) and result.startswith("Error"):
            return ToolError(name, with_hint(result))
        return result

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        # 与 `has()` 同口径（无 user 上下文 = 只看系统工具），避免
        # 「`in` 说在、`get` 说看不见」这种两套答案。
        return self.has(name)


# --------------------------------------------------------------------------
# 并发调度：按状态键冲突把一批调用切成「组内并发、组间按序」的批次
# --------------------------------------------------------------------------


def conflicts(a: Tool, b: Tool) -> bool:
    """两个工具能不能同批跑。

    冲突的确定定义：写集相交（谁最后写没有定义），或一方的写集撞上另一方的读集
    （后者会读到半程结果）。未声明读写集的工具不参与冲突判定——它们仍受
    ``concurrency_safe`` 这道粗门禁约束。
    """
    if not (a.writes or a.reads) or not (b.writes or b.reads):
        return False
    return bool((a.writes & b.writes) or (a.writes & b.reads)
                or (b.writes & a.reads))


def plan_batches(calls: list[Any], resolve: Any) -> list[list[Any]]:
    """ToolCall 列表 → 执行批次（组内可 gather，组间必须按序）。

    贪心且保持 LLM 给出的原始顺序：每个调用尽量塞进已有的靠前的批次，塞不进就开新批次。
    ``resolve(tool_name) -> Tool | None`` 由调用方提供（注册表查询）。
    """
    batches: list[list[Any]] = []
    # None 哨兵 = 这一批已封死（里面有不可并发的调用），后续调用不得再加入。
    tools_in: list[list[Tool] | None] = []
    for call in calls:
        tool = resolve(getattr(call, "name", call))
        if tool is None or not tool.concurrency_safe:
            batches.append([call])           # 不可并发者独占一批
            tools_in.append(None)
            continue
        target = next(
            (i for i, seated in enumerate(tools_in)
             if seated is not None
             and not any(conflicts(tool, other) for other in seated)),
            None)
        if target is None:
            batches.append([call])
            tools_in.append([tool])
        else:
            batches[target].append(call)
            tools_in[target].append(tool)
    return batches


class EchoTool(Tool):
    """示例工具：原样回显输入，用于验证注册与执行链路。"""

    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "回显传入的文本，用于连通性测试"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要回显的文本"}
            },
            "required": ["text"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, text: str) -> str:
        return f"echo: {text}"
