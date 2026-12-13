"""Validate the bounded JSON Schema dialect accepted for remote tools."""

from jsonschema import Draft202012Validator, SchemaError

OBJECT_KEYWORDS = {"properties", "additionalProperties", "required", "minProperties", "maxProperties"}
ARRAY_KEYWORDS = {"items", "minItems", "maxItems"}
CHOICE_KEYWORDS = {"anyOf", "oneOf", "allOf"}
SCALAR_KEYWORDS = {
    "$schema", "title", "description", "default", "examples", "type", "const", "enum",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
}
KEYWORDS = OBJECT_KEYWORDS | ARRAY_KEYWORDS | CHOICE_KEYWORDS | SCALAR_KEYWORDS
MAX_SCHEMA_DEPTH = 12
MAX_SCHEMA_NODES = 512


def checked_schema(schema):
    """Reject interpretation that could perform remote fetches or unbounded regex matching."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("远程工具 Schema 必须描述 JSON 对象")
    pending = [(schema, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if visited > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            raise ValueError("远程工具 Schema 超出复杂度限制")
        if isinstance(node, bool):
            continue
        if not isinstance(node, dict) or node.keys() - KEYWORDS:
            raise ValueError("远程工具使用了暂不支持的 Schema 约束")
        if node.get("$schema", Draft202012Validator.META_SCHEMA["$id"]) != Draft202012Validator.META_SCHEMA["$id"]:
            raise ValueError("远程工具使用了暂不支持的 Schema 版本")
        properties = node.get("properties", {})
        if not isinstance(properties, dict):
            raise ValueError("远程工具 Schema 属性无效")
        pending.extend((child, depth + 1) for child in properties.values())
        for keyword in ("items", "additionalProperties"):
            if keyword in node:
                pending.append((node[keyword], depth + 1))
        for keyword in CHOICE_KEYWORDS & node.keys():
            if not isinstance(node[keyword], list):
                raise ValueError("远程工具 Schema 条件无效")
            pending.extend((child, depth + 1) for child in node[keyword])
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("远程工具 Schema 校验失败") from None
    return Draft202012Validator(schema)
