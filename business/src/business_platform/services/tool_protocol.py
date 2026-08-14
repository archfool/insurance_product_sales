"""ServiceAgent Capability Tool 的公共参数外壳与字段路径工具。

本模块只描述模型可见的 Tool 协议，不执行 Capability，也不替代领域 Pydantic Model。
``agent.py`` 用它生成公共外壳，``orchestration.py`` 用同一套字段名生成修正路径。如果两处
各自手写字符串，Schema 可能已经改成 ``capability_input``，错误消息却仍指向旧的
``arguments``，模型就无法把错误和当前 Tool 对上。

这里的 Schema 辅助函数只读取、投影 JSON Schema。真正能否执行始终由
``ServiceCapabilityDefinition.input_model`` 再校验；即使模型侧 Schema 被错误收窄，也不能
越过运行时边界产生业务副作用。
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any, Iterable, Mapping, Sequence

CAPABILITY_INPUT_FIELD = "capability_input"
SELECTION_REASON_FIELD = "selection_reason"

_SIMPLE_JSON_PATH_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def json_path(parts: Iterable[str | int]) -> str:
    """把路径片段转换成以 ``$`` 开头、不会歧义的 JSONPath。"""

    value = "$"
    for part in parts:
        if isinstance(part, int):
            value += f"[{part}]"
        elif _SIMPLE_JSON_PATH_KEY.fullmatch(part):
            value += f".{part}"
        else:
            value += f"[{json.dumps(part, ensure_ascii=False)}]"
    return value


def relative_path(parts: Iterable[str | int]) -> str:
    """保留 Pydantic 相对位置，供开发者和程序与原始错误逐项对照。"""

    rendered = json_path(parts)
    return rendered.removeprefix("$.") if rendered != "$" else "$"


def json_pointer(parts: Iterable[str | int]) -> str:
    """把路径片段转换成 RFC 6901 JSON Pointer。"""

    def escape(part: str | int) -> str:
        return str(part).replace("~", "~0").replace("/", "~1")

    return "".join(f"/{escape(part)}" for part in parts)


def _resolved_schema(
    schema: Mapping[str, Any], root: Mapping[str, Any]
) -> Mapping[str, Any]:
    """解析当前文档内的 ``#/$defs/...`` 引用；其它引用保持原样。"""

    reference = schema.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
        return schema
    definition_name = reference.removeprefix("#/$defs/")
    definitions = root.get("$defs")
    if not isinstance(definitions, Mapping):
        return schema
    resolved = definitions.get(definition_name)
    return resolved if isinstance(resolved, Mapping) else schema


def _schema_candidates(
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    """展开一个 Schema 节点可能指向的对象分支。"""

    resolved = _resolved_schema(schema, root)
    result: list[Mapping[str, Any]] = [resolved]
    for keyword in ("oneOf", "anyOf", "allOf"):
        branches = resolved.get(keyword)
        if not isinstance(branches, list):
            continue
        for branch in branches:
            if isinstance(branch, Mapping):
                candidate = _resolved_schema(branch, root)
                if candidate not in result:
                    result.append(candidate)
    return tuple(result)


def schemas_at_path(
    schema: Mapping[str, Any],
    parts: Sequence[str | int],
) -> tuple[Mapping[str, Any], ...]:
    """尽力定位 JSON Schema 中与数据路径对应的节点。

    Pydantic 的判别联合错误位置有时会插入分支标签，例如 ``respond``。标签并不是实际
    JSON 字段；遇到这种片段时，本函数会保留当前联合候选继续查找下一段，而不是错误地把
    整条路径判为不可解析。
    """

    current: tuple[Mapping[str, Any], ...] = (schema,)
    for part in parts:
        next_nodes: list[Mapping[str, Any]] = []
        for node in current:
            for candidate in _schema_candidates(node, schema):
                if isinstance(part, int):
                    items = candidate.get("items")
                    if isinstance(items, Mapping):
                        next_nodes.append(items)
                    continue
                properties = candidate.get("properties")
                if isinstance(properties, Mapping):
                    child = properties.get(part)
                    if isinstance(child, Mapping):
                        next_nodes.append(child)
        if next_nodes:
            current = tuple(next_nodes)
            continue
        # 没有实际属性匹配时，把该段视为 Pydantic 插入的联合分支标签。下一段仍有机会在
        # 当前候选里定位；最终无法定位时，调用方只会少一项辅助信息，不会放宽业务校验。
    return tuple(_resolved_schema(item, schema) for item in current)


def allowed_fields_at_parent(
    schema: Mapping[str, Any],
    field_parts: Sequence[str | int],
) -> tuple[str, ...]:
    """返回出错字段父对象在当前 Schema 中允许出现的字段名。"""

    parent_parts = field_parts[:-1] if field_parts else ()
    allowed: set[str] = set()
    for node in schemas_at_path(schema, parent_parts):
        for candidate in _schema_candidates(node, schema):
            properties = candidate.get("properties")
            if isinstance(properties, Mapping):
                allowed.update(str(name) for name in properties)
    return tuple(sorted(allowed))


def _minimal_value(
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    *,
    depth: int,
) -> Any:
    """从 Schema 生成只包含必填字段的说明性结构，不生成可执行业务数据。"""

    if depth > 6:
        return "<按当前 Tool Schema 填写>"
    resolved = _resolved_schema(schema, root)
    if "const" in resolved:
        return resolved["const"]
    enum_values = resolved.get("enum")
    if isinstance(enum_values, list) and len(enum_values) == 1:
        return enum_values[0]

    branches = resolved.get("oneOf") or resolved.get("anyOf")
    if isinstance(branches, list):
        non_null = [
            item
            for item in branches
            if isinstance(item, Mapping) and item.get("type") != "null"
        ]
        if len(non_null) == 1:
            return _minimal_value(non_null[0], root, depth=depth + 1)
        return "<按当前 Tool Schema 选择一个合法分支并填写完整对象>"

    schema_type = resolved.get("type")
    properties = resolved.get("properties")
    if schema_type == "object" or isinstance(properties, Mapping):
        required = resolved.get("required")
        required_names = required if isinstance(required, list) else []
        return {
            str(name): _minimal_value(
                child,
                root,
                depth=depth + 1,
            )
            for name in required_names
            if isinstance((child := properties.get(name)), Mapping)
        }
    if schema_type == "array":
        return []
    if schema_type in {"number", "integer"}:
        return "<按 Schema 约束填写数值>"
    if schema_type == "boolean":
        return "<填写 true 或 false>"
    return "<填写符合 Schema 的值>"


def capability_expected_shape(business_schema: Mapping[str, Any]) -> dict[str, Any]:
    """生成 Capability Tool 公共外壳的最小正确形状。

    返回值只用于修正提示。占位文字不能直接执行，避免系统替模型猜客户档案、金额或
    Interaction 回答。
    """

    schema_copy = deepcopy(dict(business_schema))
    return {
        CAPABILITY_INPUT_FIELD: _minimal_value(schema_copy, schema_copy, depth=0),
        SELECTION_REASON_FIELD: "<填写选择该 Capability 和业务 Action 的简短理由>",
    }


def schema_expected_shape(schema: Mapping[str, Any]) -> Any:
    """为任意控制 Tool Schema 生成只含必填字段的说明性结构。"""

    schema_copy = deepcopy(dict(schema))
    return _minimal_value(schema_copy, schema_copy, depth=0)


def preservation_paths(
    *,
    rejected_input: Mapping[str, Any],
    business_schema: Mapping[str, Any],
    field_parts: Sequence[str | int],
) -> tuple[str, ...]:
    """列出本次修正时不应误删的已存在合法兄弟字段。"""

    preserved: set[str] = {json_path((SELECTION_REASON_FIELD,))}
    root_allowed = set(allowed_fields_at_parent(business_schema, field_parts[:1]))
    rejected_root = field_parts[0] if field_parts else None
    for name in rejected_input:
        if name in root_allowed and name != rejected_root:
            preserved.add(json_path((CAPABILITY_INPUT_FIELD, name)))

    if field_parts:
        parent_parts = field_parts[:-1]
        current: Any = rejected_input
        for part in parent_parts:
            if isinstance(current, Mapping) and isinstance(part, str):
                current = current.get(part)
            elif (
                isinstance(current, list)
                and isinstance(part, int)
                and part < len(current)
            ):
                current = current[part]
            else:
                current = None
                break
        allowed_siblings = set(allowed_fields_at_parent(business_schema, field_parts))
        rejected_name = field_parts[-1]
        if isinstance(current, Mapping):
            for name in current:
                if name in allowed_siblings and name != rejected_name:
                    preserved.add(
                        json_path((CAPABILITY_INPUT_FIELD, *parent_parts, name))
                    )
    return tuple(sorted(preserved))


__all__ = [
    "CAPABILITY_INPUT_FIELD",
    "SELECTION_REASON_FIELD",
    "allowed_fields_at_parent",
    "capability_expected_shape",
    "json_path",
    "json_pointer",
    "preservation_paths",
    "relative_path",
    "schema_expected_shape",
    "schemas_at_path",
]
