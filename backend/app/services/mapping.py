"""字段映射的纯逻辑：解析转换规则与金额单位、换算取值、生成内容指纹。

金额换算统一先折算成「元」再折算到目标单位，因此 分→元 = 0.01、元→分 = 100。
转换规则无法识别、单位缺失或单位未知都属于转换配置错误，由调用方拒绝该条映射，
不能退化成空值或默认值。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

# 单位 -> 折合多少元
UNIT_TO_YUAN = {
    "元": Decimal("1"),
    "yuan": Decimal("1"),
    "rmb": Decimal("1"),
    "块": Decimal("1"),
    "分": Decimal("0.01"),
    "fen": Decimal("0.01"),
    "cent": Decimal("0.01"),
    "cents": Decimal("0.01"),
    "角": Decimal("0.1"),
    "jiao": Decimal("0.1"),
}

TEXT_RULES = {"", "原样", "identity", "text", "字符串", "不转换", "none"}
AMOUNT_RULES = {"amount", "金额", "金额转换"}
_AMOUNT_PAIR = re.compile(r"(分|角|元)\s*(?:转|->|→|>|=>)\s*(分|角|元)")
_DIVIDE = re.compile(r"(?:divide|除以)\s*[:：]?\s*([0-9.]+)")
_MULTIPLY = re.compile(r"(?:multiply|乘以|scale)\s*[:：]?\s*([0-9.]+)")


class MappingError(ValueError):
    """映射配置或取值无法转换。"""


def normalize_unit(unit: str | None) -> str:
    return str(unit or "").strip().lower()


def _unit_scale(unit: str | None) -> Decimal:
    key = normalize_unit(unit)
    if not key:
        raise MappingError("金额映射缺少单位")
    try:
        return UNIT_TO_YUAN[key]
    except KeyError as exc:
        raise MappingError(f"未知金额单位：{unit}") from exc


def _display_unit(unit: str | None) -> str:
    return str(unit or "").strip()


def _factor_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def parse_conversion(
    rule: str | None,
    source_unit: str | None = None,
    target_unit: str | None = None,
) -> dict[str, str]:
    """把转换规则和单位解析为可写入回执的映射规格。

    返回键：转换类型、转换规则、来源单位、目标单位、换算系数。
    """
    raw_rule = str(rule or "").strip()
    folded = raw_rule.casefold()
    source = _display_unit(source_unit)
    target = _display_unit(target_unit)

    if folded in TEXT_RULES and not (source and target and source != target):
        return {
            "转换类型": "text",
            "转换规则": raw_rule or "原样",
            "来源单位": source,
            "目标单位": target or source,
            "换算系数": "1",
        }

    factor: Decimal | None = None
    if folded in AMOUNT_RULES or any(word in folded for word in ("金额", "amount")):
        if not source or not target:
            raise MappingError("金额映射必须同时给出来源单位和目标单位")
        factor = _unit_scale(source) / _unit_scale(target)
    else:
        pair = _AMOUNT_PAIR.search(raw_rule)
        if pair:
            source = source or pair.group(1)
            target = target or pair.group(2)
            factor = _unit_scale(pair.group(1)) / _unit_scale(pair.group(2))
        else:
            divided = _DIVIDE.search(folded)
            multiplied = _MULTIPLY.search(folded)
            if divided:
                if not source or not target:
                    raise MappingError("金额映射必须同时给出来源单位和目标单位")
                divisor = Decimal(divided.group(1))
                if divisor == 0:
                    raise MappingError("换算除数不能为 0")
                factor = Decimal("1") / divisor
            elif multiplied:
                if not source or not target:
                    raise MappingError("金额映射必须同时给出来源单位和目标单位")
                factor = Decimal(multiplied.group(1))
            elif source and target:
                factor = _unit_scale(source) / _unit_scale(target)
            else:
                raise MappingError(f"无法识别的转换规则：{raw_rule or '空'}")

    if not source or not target:
        raise MappingError("金额映射必须同时给出来源单位和目标单位")
    if factor is None or factor <= 0:
        raise MappingError("换算系数必须大于 0")
    return {
        "转换类型": "amount",
        "转换规则": raw_rule or f"{source}转{target}",
        "来源单位": source,
        "目标单位": target,
        "换算系数": _factor_text(factor),
    }


def parse_amount(raw: object) -> tuple[Decimal, str] | None:
    """解析来源金额，返回（数值, 内嵌单位）；空值返回 None，非数字一律报转换错误。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = text.replace(",", "").replace("，", "").replace(" ", "")
    text = text.replace("￥", "").replace("¥", "")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    embedded = ""
    for suffix in ("元", "分", "角"):
        if text.endswith(suffix):
            embedded = suffix
            text = text[: -len(suffix)]
            break
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise MappingError(f"来源值「{raw}」不是有效数字") from exc
    return (-value if negative else value), embedded


def convert_value(raw: object, spec: dict[str, str]) -> str:
    """按映射规格换算取值，返回展示用字符串；失败抛 MappingError。"""
    if spec.get("转换类型") != "amount":
        return "" if raw is None else str(raw)
    parsed = parse_amount(raw)
    if parsed is None:
        raise MappingError("来源值为空，无法换算")
    value, embedded = parsed
    factor = Decimal(str(spec.get("换算系数", "1")))
    if embedded and normalize_unit(embedded) != normalize_unit(spec.get("来源单位")):
        raise MappingError(
            f"来源值单位「{embedded}」与映射来源单位「{spec.get('来源单位')}」不一致"
        )
    converted = value * factor
    return format(converted.normalize(), "f")


def fingerprint(values: dict[str, str]) -> str:
    """提案内容指纹：确认时比对，防止用旧预览张冠李戴。"""
    canonical = json.dumps(values, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def file_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()
