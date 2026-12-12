"""字段映射的导入、受理、试算与生效办理。

一个导入批次共享一个「办理号」；每条映射是一张回执，记录源列、目标列、
转换规则和金额单位（来源单位/目标单位/换算系数）。后续提交、试算、重审和
确认都凭同一办理号继续，生效回执里保留金额单位，供报告和管道核对来源。
"""
from __future__ import annotations

import csv
import io
import time
from typing import Any
from uuid import uuid4

from app.services import mapping as mapping_rules
from app.services.mapping import MappingError
from app.services.report import ReportService
from app.services.anomaly import AnomalyService
from app.services.rule import RuleService
from app.store import store

FIELD_SOURCE = "源字段名"
FIELD_TARGET = "目标字段名"
FIELD_RULE = "转换规则"
FIELD_SOURCE_UNIT = "来源单位"
FIELD_TARGET_UNIT = "目标单位"
FIELD_DEFAULT = "默认值"
FIELD_REF = "登记编号"
FIELD_OWNER = "负责人"
FIELD_VERSION = "生效版本"
FIELD_NOTE = "附注"

HEADER_ALIASES = {
    "源字段名": FIELD_SOURCE, "来源字段": FIELD_SOURCE, "源列": FIELD_SOURCE,
    "source": FIELD_SOURCE, "source_field": FIELD_SOURCE, "source_column": FIELD_SOURCE,
    "目标字段名": FIELD_TARGET, "目标字段": FIELD_TARGET, "目标列": FIELD_TARGET,
    "target": FIELD_TARGET, "target_field": FIELD_TARGET, "target_column": FIELD_TARGET,
    "转换规则": FIELD_RULE, "转换": FIELD_RULE, "规则": FIELD_RULE,
    "rule": FIELD_RULE, "conversion": FIELD_RULE, "transform": FIELD_RULE,
    "来源单位": FIELD_SOURCE_UNIT, "源单位": FIELD_SOURCE_UNIT,
    "source_unit": FIELD_SOURCE_UNIT, "from_unit": FIELD_SOURCE_UNIT, "unit_from": FIELD_SOURCE_UNIT,
    "目标单位": FIELD_TARGET_UNIT, "目标单位名": FIELD_TARGET_UNIT,
    "target_unit": FIELD_TARGET_UNIT, "to_unit": FIELD_TARGET_UNIT, "unit_to": FIELD_TARGET_UNIT,
    "单位": FIELD_TARGET_UNIT,
    "默认值": FIELD_DEFAULT, "缺省值": FIELD_DEFAULT,
    "default": FIELD_DEFAULT, "default_value": FIELD_DEFAULT,
    "登记编号": FIELD_REF, "编号": FIELD_REF, "ref": FIELD_REF, "reference": FIELD_REF,
    "负责人": FIELD_OWNER, "owner": FIELD_OWNER,
    "生效版本": FIELD_VERSION, "版本": FIELD_VERSION, "version": FIELD_VERSION,
    "附注": FIELD_NOTE, "备注": FIELD_NOTE, "note": FIELD_NOTE, "remark": FIELD_NOTE,
}

PREVIEW = "预览"
ACCEPTED = "已受理"
PENDING = "待确认"
NEEDS_REVIEW = "需重审"
EFFECTIVE = "已生效"
VOID = "已失效"


# ---------------------------------------------------------------- 文件解析

def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _rows_from_text(text: str) -> list[list[str]]:
    stripped = text.lstrip("﻿").strip("\r\n")
    if not stripped.strip():
        return []
    first = stripped.splitlines()[0]
    delimiter = "\t" if "\t" in first else ","
    if "|" in first and delimiter == ",":
        delimiter = "|"
    reader = csv.reader(io.StringIO(stripped), delimiter=delimiter)
    rows = []
    for row in reader:
        cells = [cell.strip().strip('"').strip() for cell in row]
        if delimiter == "|" and cells and cells[0] == "":
            cells = cells[1:]
        if delimiter == "|" and cells and cells[-1] == "":
            cells = cells[:-1]
        if not any(cells):
            continue
        if all(set(cell) <= set("-: ") for cell in cells if cell):
            continue  # markdown 分隔行
        rows.append(cells)
    return rows


def parse_file(raw: bytes) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """解析字段映射文件，返回（可受理行, 解析失败行）。"""
    rows = _rows_from_text(_decode(raw))
    if not rows:
        return [], [{"行号": 0, "错误": "字段映射文件为空"}]
    header = [HEADER_ALIASES.get(cell.strip().casefold(), HEADER_ALIASES.get(cell.strip(), cell.strip()))
              for cell in rows[0]]
    if FIELD_SOURCE not in header or FIELD_TARGET not in header or FIELD_RULE not in header:
        return [], [{
            "行号": 1,
            "错误": "缺少必需列：源字段名、目标字段名、转换规则",
            "识别到的列": header,
        }]
    accepted: list[dict[str, str]] = []
    rejected: list[dict[str, Any]] = []
    seen_targets: dict[str, int] = {}
    for offset, cells in enumerate(rows[1:], start=2):
        values = {
            name: (cells[index] if index < len(cells) else "")
            for index, name in enumerate(header) if name
        }
        record = {
            FIELD_SOURCE: values.get(FIELD_SOURCE, "").strip(),
            FIELD_TARGET: values.get(FIELD_TARGET, "").strip(),
            FIELD_RULE: values.get(FIELD_RULE, "").strip(),
            FIELD_SOURCE_UNIT: values.get(FIELD_SOURCE_UNIT, "").strip(),
            FIELD_TARGET_UNIT: values.get(FIELD_TARGET_UNIT, "").strip(),
            FIELD_DEFAULT: values.get(FIELD_DEFAULT, "").strip(),
            FIELD_REF: values.get(FIELD_REF, "").strip(),
            FIELD_OWNER: values.get(FIELD_OWNER, "").strip(),
            FIELD_VERSION: values.get(FIELD_VERSION, "").strip(),
            FIELD_NOTE: values.get(FIELD_NOTE, "").strip(),
        }
        missing = [name for name in (FIELD_SOURCE, FIELD_TARGET, FIELD_RULE) if not record[name]]
        if missing:
            rejected.append({"行号": offset, "错误": f"缺少必填列：{'、'.join(missing)}", "内容": record})
            continue
        try:
            spec = mapping_rules.parse_conversion(
                record[FIELD_RULE], record[FIELD_SOURCE_UNIT], record[FIELD_TARGET_UNIT]
            )
        except MappingError as exc:
            rejected.append({"行号": offset, "错误": f"转换规则无效：{exc}", "内容": record})
            continue
        if record[FIELD_TARGET] in seen_targets:
            rejected.append({
                "行号": offset,
                "错误": f"同一文件内目标列「{record[FIELD_TARGET]}」重复（首次出现在第 {seen_targets[record[FIELD_TARGET]]} 行）",
                "内容": record,
            })
            continue
        seen_targets[record[FIELD_TARGET]] = offset
        record.update({k: str(v) for k, v in spec.items()})
        record["行号"] = str(offset)
        accepted.append(record)
    return accepted, rejected


# ---------------------------------------------------------------- 回执读写

def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_case() -> str:
    return f"MR-{time.strftime('%Y%m%d')}-{uuid4().hex[:8].upper()}"


def _next_id(module: str) -> int:
    return max((int(row.get("id", 0)) for row in store.rows(module)), default=0) + 1


def _receipts(case: str) -> list[dict[str, Any]]:
    return [r for r in store.rows("mapreceipt") if r.get("办理号") == case]


def resolve_case(key: str | int | None) -> str | None:
    if key is None:
        return None
    text = str(key).strip()
    if not text:
        return None
    receipts = store.rows("mapreceipt")
    if any(r.get("办理号") == text for r in receipts):
        return text
    if text.isdigit():
        receipt = next((r for r in receipts if int(r.get("id", 0)) == int(text)), None)
        if receipt:
            return str(receipt.get("办理号"))
    receipt = next((r for r in receipts if r.get("登记编号") == text), None)
    return str(receipt.get("办理号")) if receipt else None


def _spec(receipt: dict[str, Any]) -> dict[str, str]:
    return {
        "转换类型": str(receipt.get("转换类型") or "text"),
        "转换规则": str(receipt.get("转换规则") or "原样"),
        "来源单位": str(receipt.get("来源单位") or ""),
        "目标单位": str(receipt.get("目标单位") or ""),
        "换算系数": str(receipt.get("换算系数") or "1"),
    }


def receipt_view(receipt: dict[str, Any]) -> dict[str, Any]:
    """对外回执：金额单位始终随映射规格返回。"""
    view = {
        "id": receipt.get("id"),
        "办理号": receipt.get("办理号"),
        "批次号": receipt.get("批次号"),
        "状态": receipt.get("状态"),
        "文件名称": receipt.get("文件名称"),
        "文件摘要": receipt.get("文件摘要"),
        "行号": receipt.get("行号"),
        "源字段名": receipt.get("源字段名"),
        "目标字段名": receipt.get("目标字段名"),
        "转换规则": receipt.get("转换规则"),
        "转换类型": receipt.get("转换类型"),
        "来源单位": receipt.get("来源单位"),
        "目标单位": receipt.get("目标单位"),
        "换算系数": receipt.get("换算系数"),
        "金额单位": {
            "来源单位": receipt.get("来源单位"),
            "目标单位": receipt.get("目标单位"),
            "换算系数": receipt.get("换算系数"),
        },
        "默认值": receipt.get("默认值"),
        "登记编号": receipt.get("登记编号"),
        "负责人": receipt.get("负责人"),
        "生效版本": receipt.get("生效版本"),
        "附注": receipt.get("附注"),
        "提案指纹": receipt.get("提案指纹"),
        "映射规格": _spec(receipt),
        "冲突": receipt.get("冲突", []),
        "需重审的列": receipt.get("需重审的列", []),
        "试算编号": receipt.get("试算编号"),
        "报告编号": receipt.get("报告编号"),
        "隔离": bool(receipt.get("隔离")),
        "版本": receipt.get("版本"),
        "映射回执": {
            "办理号": receipt.get("办理号"),
            "源字段名": receipt.get("源字段名"),
            "目标字段名": receipt.get("目标字段名"),
            "转换规则": receipt.get("转换规则"),
            "转换类型": receipt.get("转换类型"),
            "金额单位": {
                "来源单位": receipt.get("来源单位"),
                "目标单位": receipt.get("目标单位"),
                "换算系数": receipt.get("换算系数"),
            },
            "提案指纹": receipt.get("提案指纹"),
            "状态": receipt.get("状态"),
        },
    }
    if receipt.get("重审"):
        view["重审"] = receipt["重审"]
    if receipt.get("生效时间"):
        view["生效时间"] = receipt["生效时间"]
    return view


def case_view(case: str) -> dict[str, Any] | None:
    receipts = _receipts(case)
    if not receipts:
        return None
    ordered = sorted(receipts, key=lambda r: (int(r.get("id", 0))))
    statuses = {r.get("状态") for r in ordered}
    status = next((s for s in (NEEDS_REVIEW, PENDING, ACCEPTED, EFFECTIVE, VOID, PREVIEW) if s in statuses), ordered[0].get("状态"))
    trials = [t for t in store.rows("maptrial") if t.get("办理号") == case]
    return {
        "办理号": case,
        "批次号": ordered[0].get("批次号"),
        "状态": status,
        "文件名称": ordered[0].get("文件名称"),
        "文件摘要": ordered[0].get("文件摘要"),
        "映射数": len(ordered),
        "回执": [receipt_view(r) for r in ordered],
        "需重审的列": sorted({col for r in ordered for col in r.get("需重审的列", [])}),
        "试算": [_trial_view(t) for t in sorted(trials, key=lambda t: int(t.get("id", 0)))],
        "可用动作": (
            ["review", "trial"] if status == NEEDS_REVIEW
            else ["submit", "trial"] if status == PREVIEW
            else ["trial", "confirm"] if status in (ACCEPTED, PENDING)
            else []
        ),
    }


def _trial_view(trial: dict[str, Any]) -> dict[str, Any]:
    return {
        "试算编号": trial.get("试算编号"),
        "办理号": trial.get("办理号"),
        "轮次": trial.get("轮次"),
        "状态": trial.get("状态"),
        "样本名称": trial.get("样本名称"),
        "样本行数": trial.get("样本行数"),
        "报告编号": trial.get("报告编号"),
        "隔离": bool(trial.get("隔离")),
        "版本": trial.get("版本"),
        "需重审的列": trial.get("需重审的列", []),
        "转换错误": trial.get("转换错误", 0),
        "映射回执": trial.get("映射回执", []),
        "创建时间": trial.get("创建时间"),
    }


# ---------------------------------------------------------------- 冲突判定

def _equivalent(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if str(a.get("源字段名", "")).strip() != str(b.get("源字段名", "")).strip():
        return False
    a_factor = str(a.get("换算系数") or "1")
    b_factor = str(b.get("换算系数") or "1")
    if a_factor != b_factor:
        return False
    a_type = a.get("转换类型") or "text"
    b_type = b.get("转换类型") or "text"
    return a_type == b_type


def effective_mappings(exclude_case: str | None = None) -> list[dict[str, Any]]:
    """当前已生效的映射：生效回执优先，兼收直接确认的字段映射记录。"""
    found: list[dict[str, Any]] = []
    for receipt in store.rows("mapreceipt"):
        if receipt.get("状态") != EFFECTIVE:
            continue
        if exclude_case and receipt.get("办理号") == exclude_case:
            continue
        found.append({
            "源字段名": str(receipt.get("源字段名", "")),
            "目标字段名": str(receipt.get("目标字段名", "")),
            "转换规则": str(receipt.get("转换规则", "")),
            "转换类型": receipt.get("转换类型"),
            "来源单位": receipt.get("来源单位", ""),
            "目标单位": receipt.get("目标单位", ""),
            "换算系数": str(receipt.get("换算系数") or "1"),
            "办理号": receipt.get("办理号"),
            "登记编号": receipt.get("登记编号"),
            "来源": "映射回执",
        })
    for row in store.rows("fieldmap"):
        if row.get("status") != "已确认":
            continue
        if exclude_case and row.get("办理号") == exclude_case:
            continue
        spec = {
            "转换类型": row.get("转换类型") or ("amount" if row.get("来源单位") or row.get("目标单位") else "text"),
            "来源单位": row.get("来源单位", ""),
            "目标单位": row.get("目标单位", ""),
            "换算系数": str(row.get("换算系数") or "1"),
        }
        if spec["换算系数"] == "1" and (spec["来源单位"] or spec["目标单位"]):
            try:
                parsed = mapping_rules.parse_conversion(
                    row.get("转换规则"), spec["来源单位"], spec["目标单位"]
                )
                spec.update({"换算系数": parsed["换算系数"], "转换类型": parsed["转换类型"]})
            except MappingError:
                pass
        candidate = {
            "源字段名": str(row.get("源字段名", "")),
            "目标字段名": str(row.get("目标字段名", "")),
            "转换规则": str(row.get("转换规则", "")),
            "转换类型": spec["转换类型"],
            "来源单位": spec["来源单位"],
            "目标单位": spec["目标单位"],
            "换算系数": spec["换算系数"],
            "办理号": row.get("办理号"),
            "登记编号": row.get("登记编号"),
            "来源": "字段映射",
        }
        if not any(_equivalent(candidate, existing) and existing.get("目标字段名") == candidate["目标字段名"]
                   for existing in found):
            found.append(candidate)
    return found


def _conflicts_for(receipt: dict[str, Any], effective: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conflicts = []
    for other in effective:
        if other.get("目标字段名") != receipt.get("目标字段名"):
            continue
        if _equivalent(receipt, other):
            continue
        conflicts.append({
            "目标字段名": receipt.get("目标字段名"),
            "本提案源字段名": receipt.get("源字段名"),
            "本提案来源单位": receipt.get("来源单位", ""),
            "本提案目标单位": receipt.get("目标单位", ""),
            "本提案换算系数": receipt.get("换算系数", "1"),
            "已生效源字段名": other.get("源字段名"),
            "已生效来源单位": other.get("来源单位", ""),
            "已生效目标单位": other.get("目标单位", ""),
            "已生效换算系数": other.get("换算系数", "1"),
            "已生效办理号": other.get("办理号"),
            "已生效登记编号": other.get("登记编号"),
            "说明": (
                f"目标列「{receipt.get('目标字段名')}」已由源列「{other.get('源字段名')}」"
                f"（{other.get('来源单位') or '-'}→{other.get('目标单位') or '-'}）生效，"
                f"本提案来自「{receipt.get('源字段名')}」，需重审差异"
            ),
        })
    return conflicts


def _refresh_conflicts(case: str) -> tuple[list[dict[str, Any]], list[str]]:
    receipts = _receipts(case)
    effective = effective_mappings(exclude_case=case)
    all_conflicts: list[dict[str, Any]] = []
    columns: set[str] = set()
    for receipt in receipts:
        conflicts = _conflicts_for(receipt, effective)
        receipt["冲突"] = conflicts
        receipt["需重审的列"] = sorted({c["目标字段名"] for c in conflicts})
        all_conflicts.extend(conflicts)
        columns.update(receipt["需重审的列"])
    return all_conflicts, sorted(columns)


# ---------------------------------------------------------------- 导入

def import_content(
    raw: bytes,
    *,
    filename: str = "fieldmap.csv",
    owner: str = "字段映射导入",
    version: str = "1.0",
) -> dict[str, Any]:
    """从字段映射文件导入映射提案，返回导入回执（预览）。"""
    accepted, rejected = parse_file(raw)
    if not accepted:
        return {
            "ok": False,
            "message": "字段映射文件没有可受理的行",
            "文件名称": filename,
            "拒绝": rejected,
        }
    case = _new_case()
    batch = f"MF-{time.strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:4].upper()}"
    digest = mapping_rules.file_digest(_decode(raw))
    now = _now()
    effective = effective_mappings(exclude_case=case)
    receipts: list[dict[str, Any]] = []
    with store.edit_many(["mapreceipt", "fieldmap"]) as records:
        receipt_rows = records["mapreceipt"]
        field_rows = records["fieldmap"]
        next_receipt_id = max((int(r.get("id", 0)) for r in receipt_rows), default=0) + 1
        next_field_id = max((int(r.get("id", 0)) for r in field_rows), default=0) + 1
        for record in accepted:
            fingerprint = mapping_rules.fingerprint({
                FIELD_SOURCE: record[FIELD_SOURCE],
                FIELD_TARGET: record[FIELD_TARGET],
                **_spec(record),
            })
            receipt = {
                "id": next_receipt_id,
                "办理号": case,
                "批次号": batch,
                "状态": PREVIEW,
                "文件名称": filename,
                "文件摘要": digest,
                "行号": record["行号"],
                FIELD_SOURCE: record[FIELD_SOURCE],
                FIELD_TARGET: record[FIELD_TARGET],
                FIELD_RULE: record[FIELD_RULE],
                "转换类型": record["转换类型"],
                FIELD_SOURCE_UNIT: record[FIELD_SOURCE_UNIT],
                FIELD_TARGET_UNIT: record[FIELD_TARGET_UNIT],
                "换算系数": record["换算系数"],
                FIELD_DEFAULT: record[FIELD_DEFAULT],
                FIELD_REF: record[FIELD_REF] or f"FIEL-{case[-6:]}-{next_receipt_id:02d}",
                FIELD_OWNER: record[FIELD_OWNER] or owner,
                FIELD_VERSION: record[FIELD_VERSION] or version,
                FIELD_NOTE: record[FIELD_NOTE],
                "提案指纹": fingerprint,
                "冲突": [],
                "需重审的列": [],
                "隔离": False,
                "版本": "",
                "创建时间": now,
                "更新时间": now,
            }
            receipt["冲突"] = _conflicts_for(receipt, effective)
            receipt["需重审的列"] = sorted({c["目标字段名"] for c in receipt["冲突"]})
            receipt_rows.append(receipt)
            receipts.append(receipt)

            field_rows.append({
                "id": next_field_id,
                "status": "待确认",
                "pending": True,
                "abnormal": bool(receipt["冲突"]),
                "源字段名": record[FIELD_SOURCE],
                "目标字段名": record[FIELD_TARGET],
                "转换规则": record[FIELD_RULE],
                "默认值": record[FIELD_DEFAULT],
                "来源单位": record[FIELD_SOURCE_UNIT],
                "目标单位": record[FIELD_TARGET_UNIT],
                "换算系数": record["换算系数"],
                "登记编号": receipt["登记编号"],
                "负责人": receipt[FIELD_OWNER],
                "生效版本": receipt[FIELD_VERSION],
                "附注": f"导入提案 {case}",
                "办理号": case,
                "提案指纹": fingerprint,
            })
            next_receipt_id += 1
            next_field_id += 1

    views = [receipt_view(r) for r in receipts]
    columns = sorted({col for r in receipts for col in r["需重审的列"]})
    return {
        "ok": True,
        "message": f"已导入 {len(receipts)} 条字段映射提案，办理号 {case}",
        "办理号": case,
        "批次号": batch,
        "文件名称": filename,
        "文件摘要": digest,
        "提案数": len(receipts),
        "拒绝数": len(rejected),
        "导入回执": views,
        "回执": views,
        "拒绝": rejected,
        "需重审的列": columns,
        "冲突": [c for r in receipts for c in r["冲突"]],
        "状态": PREVIEW,
    }


# ---------------------------------------------------------------- 提交受理

def submit_case(key: str) -> dict[str, Any]:
    case = resolve_case(key)
    if case is None:
        return {"ok": False, "message": f"未找到办理号 {key} 的映射回执"}
    receipts = _receipts(case)
    if not any(r.get("状态") == PREVIEW for r in receipts):
        view = case_view(case)
        return {
            "ok": True,
            "message": "该办理号已受理，沿用原受理回执",
            "办理号": case,
            "受理回执": [receipt_view(r) for r in receipts],
            "需重审的列": view["需重审的列"] if view else [],
            "状态": view["状态"] if view else None,
        }
    with store.edit("mapreceipt"):
        conflicts, columns = _refresh_conflicts(case)
        for receipt in _receipts(case):
            if receipt.get("状态") == PREVIEW:
                receipt["状态"] = ACCEPTED
                receipt["更新时间"] = _now()
    view = case_view(case)
    return {
        "ok": True,
        "message": f"已受理 {len(receipts)} 条字段映射提案，办理号 {case}",
        "办理号": case,
        "状态": ACCEPTED,
        "受理回执": view["回执"] if view else [],
        "需重审的列": columns,
        "冲突": conflicts,
    }


# ---------------------------------------------------------------- 试算

def _rule_list(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    raw_rules = payload.get("规则") or payload.get("rules")
    if raw_rules:
        return [r for r in raw_rules if isinstance(r, dict)], None
    ruleset_id = payload.get("规则集编号", payload.get("ruleset_id"))
    if ruleset_id in (None, ""):
        return [], "试算需要提供规则或规则集编号"
    try:
        ruleset_id = int(ruleset_id)
    except (TypeError, ValueError):
        return [], f"规则集编号无效：{ruleset_id}"
    from app.services import service_for

    info = service_for("ruleset").get_ruleset_pipeline(ruleset_id)
    if not info.get("found"):
        return [], f"规则集 {ruleset_id} 不存在"
    rules = [
        {
            "规则名称": row.get("规则名称"),
            "适用字段": row.get("适用字段"),
            "校验类型": row.get("校验类型"),
            "阈值参数": row.get("阈值参数"),
        }
        for row in info.get("rules", [])
    ]
    if not rules:
        return [], f"规则集 {ruleset_id} 中没有可执行规则"
    return rules, None


def _normalise_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("样本") or payload.get("rows") or payload.get("samples") or []
    if isinstance(rows, dict):
        rows = rows.get("rows") or rows.get("样本") or []
    return [dict(row) for row in rows if isinstance(row, dict)]


def _mapping_index(receipts: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    by_target = {str(r.get("目标字段名")): r for r in receipts}
    columns = sorted(by_target)
    return by_target, columns


def _apply_mapping(
    row: dict[str, Any], receipt: dict[str, Any]
) -> tuple[Any, str | None, bool]:
    """返回（转换后的值, 转换错误, 是否采用默认值）。转换错误绝不按默认值填空。"""
    source = str(receipt.get("源字段名"))
    spec = _spec(receipt)
    present = source in row
    raw = row.get(source)
    if (not present or str(raw).strip() == "") and receipt.get("默认值") not in (None, ""):
        if spec["转换类型"] != "amount":
            return receipt.get("默认值"), None, True
        raw = receipt.get("默认值")
    try:
        return mapping_rules.convert_value(raw, spec), None, False
    except MappingError as exc:
        return None, str(exc), False


def _evaluate(
    rows: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    rules: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], int, list[str]]:
    """按映射回执解析金额列，再用解析后的值计算阈值。"""
    by_target, targets = _mapping_index(receipts)
    by_source = {str(r.get("源字段名")): r for r in receipts}
    results: list[dict[str, Any]] = []
    source_columns: set[str] = set()
    conversion_errors = 0
    conversion_columns: set[str] = set()

    rule_service = RuleService()
    for index, row in enumerate(rows, start=1):
        converted: dict[str, Any] = {}
        row_issues: list[dict[str, Any]] = []
        failed_targets: dict[str, str] = {}
        for receipt in receipts:
            target = str(receipt.get("目标字段名"))
            value, error, used_default = _apply_mapping(row, receipt)
            if error:
                conversion_errors += 1
                conversion_columns.add(target)
                failed_targets.setdefault(target, error)
                row_issues.append({
                    "rule_name": "字段映射",
                    "rule_id": receipt.get("id"),
                    "check_type": "映射转换",
                    "field": target,
                    "source": receipt.get("源字段名"),
                    "message": error,
                    "conversion_error": True,
                })
                continue
            converted[target] = value
            converted[str(receipt.get("源字段名"))] = value
            if used_default:
                row_issues.append({
                    "rule_name": "字段映射",
                    "rule_id": receipt.get("id"),
                    "check_type": "默认值",
                    "field": target,
                    "source": receipt.get("源字段名"),
                    "message": f"源列缺失，采用默认值 {receipt.get('默认值')}",
                    "conversion_error": False,
                    "informational": True,
                })
        for rule in rules:
            field = str(rule.get("适用字段") or rule.get("字段") or "")
            check_type = str(rule.get("校验类型") or "")
            threshold = rule_service._parse_threshold(str(rule.get("阈值参数") or "0"))
            if field in failed_targets:
                continue  # 已有转换错误，不再以 0 或空值参与阈值计算
            value = converted.get(field, row.get(field))
            source_receipt = by_target.get(field) or by_source.get(field)
            if source_receipt is not None:
                source_columns.add(str(source_receipt.get("源字段名")))
                lookup_field = str(source_receipt.get("目标字段名"))
                value = converted.get(lookup_field, value)
            passed = rule_service._simulate_check({field: value}, field, check_type, threshold)
            if not passed:
                row_issues.append({
                    "rule_name": rule.get("规则名称"),
                    "rule_id": rule.get("id", rule.get("规则编号")),
                    "check_type": check_type,
                    "field": str(source_receipt.get("目标字段名")) if source_receipt else field,
                    "source": str(source_receipt.get("源字段名")) if source_receipt else field,
                    "message": f"阈值校验未通过（阈值 {rule.get('阈值参数')}，取值 {value}）",
                    "conversion_error": False,
                })
        blocking = [issue for issue in row_issues if not issue.get("informational")]
        results.append({
            "row_index": index,
            "passed": not blocking,
            "issues": blocking,
            "informational": [i for i in row_issues if i.get("informational")],
        })
    return results, sorted(source_columns), conversion_errors, sorted(conversion_columns)


def start_trial(key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """凭办理号提交一轮小样复验，使用映射回执解析金额列后再计算阈值。"""
    case = resolve_case(key)
    if case is None:
        return {"ok": False, "message": f"未找到办理号 {key} 的映射回执"}
    receipts = _receipts(case)
    if not receipts:
        return {"ok": False, "message": f"办理号 {case} 没有可用的映射回执"}
    if all(r.get("状态") in (VOID,) for r in receipts):
        return {"ok": False, "message": f"办理号 {case} 的映射回执已失效，不能试算"}
    if any(r.get("状态") in (PREVIEW, ACCEPTED) for r in receipts):
        # 预览/已受理的导入回执可直接用于试算，试算前先受理（幂等）。
        submitted = submit_case(case)
        if not submitted.get("ok"):
            return submitted
        receipts = _receipts(case)
    rows = _normalise_rows(payload)
    if not rows:
        return {"ok": False, "办理号": case, "message": "试算需要至少一行样本"}
    rules, error = _rule_list(payload)
    if error:
        return {"ok": False, "办理号": case, "message": error}

    existing = next(
        (
            t for t in store.rows("maptrial")
            if t.get("办理号") == case and t.get("状态") in (PENDING, NEEDS_REVIEW)
        ),
        None,
    )
    if existing is not None:
        view = case_view(case)
        return {
            "ok": True,
            "重复": True,
            "办理号": case,
            "试算编号": existing.get("试算编号"),
            "状态": existing.get("状态"),
            "message": "该办理号已有待确认的试算，不能另开一轮；请凭同一办理号继续该试算",
            "试算": _trial_view(existing),
            "需重审的列": existing.get("需重审的列", []),
            "回执": view["回执"] if view else [],
        }

    if any(r.get("状态") == PREVIEW for r in receipts):
        # 预览回执可直接用于试算，试算前先受理（幂等）。
        submitted = submit_case(case)
        if not submitted.get("ok"):
            return submitted
        receipts = _receipts(case)
    # 受理后可能因并发生效映射产生新的差异列，先按最新回执刷新再决定试算版本。
    with store.edit("mapreceipt"):
        _refresh_conflicts(case)
        receipts = _receipts(case)

    with store.edit("mapreceipt"):
        conflicts, columns = _refresh_conflicts(case)
        for receipt in _receipts(case):
            receipt["冲突"] = _conflicts_for(receipt, effective_mappings(exclude_case=case))
            receipt["需重审的列"] = sorted({c["目标字段名"] for c in receipt["冲突"]})
        columns = sorted({c for r in _receipts(case) for c in r.get("需重审的列", [])})
        isolated = bool(columns)
        round_no = len([t for t in store.rows("maptrial") if t.get("办理号") == case]) + 1
        version = f"独立-v{round_no}" if isolated else f"正式-v{round_no}"
        results, source_columns, conversion_errors, conversion_columns = _evaluate(rows, receipts, rules)
        trial_no = f"TRL-{case[-8:]}-{round_no}"
        task_ref = trial_no
        metadata = {
            "映射回执": case,
            "映射版本": version,
            "源列": ",".join(source_columns),
            "目标列": ",".join(sorted({str(r.get('目标字段名')) for r in receipts})),
            "试算编号": trial_no,
            "隔离": isolated,
            "需重审的列": columns,
            "转换错误列": conversion_columns,
            "映射明细": [receipt_view(r)["映射回执"] for r in receipts],
        }
        report_result = ReportService().generate_pipeline_report(
            task_ref, results,
            status=PENDING if isolated else "已确认",
            metadata=metadata,
        )
        report_ref = str(report_result.get("report", {}).get("id", ""))
        AnomalyService().record_pipeline_anomalies(report_ref, results)
        trial = {
            "id": _next_id("maptrial"),
            "试算编号": trial_no,
            "办理号": case,
            "轮次": round_no,
            "状态": NEEDS_REVIEW if isolated else PENDING,
            "样本名称": str(payload.get("样本名称") or payload.get("sample_name") or f"样本{round_no}"),
            "样本行数": len(rows),
            "规则": rules,
            "报告编号": report_ref,
            "隔离": isolated,
            "版本": version,
            "需重审的列": columns,
            "转换错误": conversion_errors,
            "转换错误列": conversion_columns,
            "映射回执": [receipt_view(r)["映射回执"] for r in receipts],
            "创建时间": _now(),
        }
        store.rows("maptrial").append(trial)
        for receipt in _receipts(case):
            receipt["状态"] = NEEDS_REVIEW if isolated else PENDING
            receipt["试算编号"] = trial_no
            receipt["报告编号"] = report_ref
            receipt["隔离"] = isolated
            receipt["版本"] = version
            receipt["更新时间"] = _now()

    report = report_result.get("report", {})
    return {
        "ok": True,
        "办理号": case,
        "试算编号": trial_no,
        "版本": version,
        "隔离": isolated,
        "状态": trial["状态"],
        "message": (
            f"试算完成（{version}）：{report_result.get('passed')}/{len(results)} 通过"
            + ("；该试算仅具隔离资格，差异需重审后才能生效" if isolated else "")
        ),
        "报告": report,
        "报告编号": report_ref,
        "源列": metadata["源列"],
        "目标列": metadata["目标列"],
        "映射回执": case,
        "映射明细": metadata["映射明细"],
        "转换错误": conversion_errors,
        "转换错误列": conversion_columns,
        "需重审的列": columns,
        "冲突": conflicts,
        "试算": _trial_view(trial),
    }


# ---------------------------------------------------------------- 确认生效

def confirm_case(key: str) -> dict[str, Any]:
    case = resolve_case(key)
    if case is None:
        return {"ok": False, "message": f"未找到办理号 {key} 的映射回执"}
    receipts = _receipts(case)
    if not receipts:
        return {"ok": False, "message": f"办理号 {case} 没有可确认的映射回执"}
    if all(r.get("状态") == EFFECTIVE for r in receipts):
        view = case_view(case)
        return {
            "ok": True,
            "message": "映射已生效",
            "办理号": case,
            "状态": EFFECTIVE,
            "生效映射回执": view["回执"] if view else [],
        }

    if any(r.get("状态") == VOID for r in receipts):
        return {"ok": False, "办理号": case, "message": "映射回执已失效，不能确认生效"}

    with store.edit_many(["mapreceipt", "maptrial", "report"]) as records:
        trial = next(
            (t for t in records["maptrial"]
             if t.get("办理号") == case and t.get("状态") in (PENDING, "已确认")),
            None,
        )
        conflicts, columns = _refresh_conflicts(case)
        if columns:
            for receipt in _receipts(case):
                receipt["状态"] = NEEDS_REVIEW
                receipt["隔离"] = True
                receipt["更新时间"] = _now()
            if trial is not None:
                trial["状态"] = NEEDS_REVIEW
                trial["需重审的列"] = columns
        else:
            for receipt in _receipts(case):
                receipt["状态"] = EFFECTIVE
                receipt["需重审的列"] = []
                receipt["冲突"] = []
                receipt["隔离"] = False
                receipt["生效时间"] = _now()
                receipt["更新时间"] = _now()
                if not receipt.get("生效版本") or receipt["生效版本"] == "1.0":
                    prior = len([m for m in effective_mappings(exclude_case=case)
                                 if m.get("目标字段名") == receipt.get("目标字段名")])
                    receipt["生效版本"] = f"v{prior + 1}"
            if trial is not None and trial.get("状态") == PENDING:
                trial["状态"] = "已确认"
                report = next(
                    (r for r in records["report"] if str(r.get("id")) == str(trial.get("报告编号"))),
                    None,
                )
                if report is not None:
                    report["status"] = "已确认"
                    report["pending"] = False

    if columns:
        view = case_view(case)
        return {
            "ok": False,
            "conflict": True,
            "办理号": case,
            "状态": NEEDS_REVIEW,
            "message": (
                "目标列已有另一份生效映射，后到的预览确认不能静默覆盖；"
                f"需重审的列：{'、'.join(columns)}"
            ),
            "需重审的列": columns,
            "冲突": conflicts,
            "受理回执": view["回执"] if view else [],
            "后续": f"POST /api/fieldmap/receipts/{case}/review 提交重审决定，再凭同一办理号确认",
        }

    # 同步导入时生成的字段映射记录
    with store.edit("fieldmap"):
        for row in store.rows("fieldmap"):
            if row.get("办理号") != case:
                continue
            match = next((r for r in _receipts(case) if r.get("登记编号") == row.get("登记编号")), None)
            if match is None:
                continue
            row["status"] = "已确认"
            row["pending"] = False
            row["abnormal"] = False
            row["生效版本"] = match.get("生效版本")
            row["转换规则"] = match.get("转换规则")
            row["来源单位"] = match.get("来源单位")
            row["目标单位"] = match.get("目标单位")
            row["换算系数"] = match.get("换算系数")
    view = case_view(case)
    return {
        "ok": True,
        "办理号": case,
        "状态": EFFECTIVE,
        "message": f"字段映射已生效，办理号 {case}",
        "生效映射回执": view["回执"] if view else [],
        "金额单位": [
            {
                "目标字段名": r.get("目标字段名"),
                "来源单位": r.get("来源单位"),
                "目标单位": r.get("目标单位"),
                "换算系数": r.get("换算系数"),
            }
            for r in _receipts(case)
        ],
        "需重审的列": [],
    }


# ---------------------------------------------------------------- 重审

def review_case(key: str, payload: dict[str, Any]) -> dict[str, Any]:
    case = resolve_case(key)
    if case is None:
        return {"ok": False, "message": f"未找到办理号 {key} 的映射回执"}
    receipts = _receipts(case)
    if not receipts:
        return {"ok": False, "message": f"办理号 {case} 没有映射回执"}
    decision = str(payload.get("决定") or payload.get("decision") or "").strip().lower()
    replace = decision in ("替换", "replace", "supersede", "采用", "take")
    keep = decision in ("保留", "keep", "refuse", "拒绝", "放弃")
    if not replace and not keep:
        return {
            "ok": False,
            "办理号": case,
            "message": "重审决定必须是「替换」或「保留」",
            "需重审的列": sorted({c for r in receipts for c in r.get("需重审的列", [])}),
        }
    columns = sorted({str(c) for c in (payload.get("列") or payload.get("columns") or [])})
    if not columns:
        columns = sorted({c for r in receipts for c in r.get("需重审的列", [])})
    note = str(payload.get("说明") or payload.get("remark") or "").strip()
    now = _now()
    reviewed: list[dict[str, Any]] = []
    if keep:
        with store.edit("mapreceipt"):
            for receipt in _receipts(case):
                receipt["状态"] = VOID
                receipt["隔离"] = False
                receipt["需重审的列"] = []
                receipt["冲突"] = []
                receipt["重审"] = {"决定": "保留", "列": columns, "说明": note, "时间": now}
                receipt["更新时间"] = now
        with store.edit("maptrial"):
            for trial in store.rows("maptrial"):
                if trial.get("办理号") == case and trial.get("状态") in (PENDING, NEEDS_REVIEW):
                    trial["状态"] = VOID
        with store.edit("fieldmap"):
            for row in store.rows("fieldmap"):
                if row.get("办理号") == case:
                    row["status"] = "已撤回"
                    row["pending"] = False
        view = case_view(case)
        return {
            "ok": True,
            "办理号": case,
            "状态": VOID,
            "message": "已保留原有生效映射，本提案作废",
            "回执": view["回执"] if view else [],
            "需重审的列": [],
        }

    with store.edit_many(["mapreceipt", "fieldmap"]) as records:
        receipt_rows = records["mapreceipt"]
        field_rows = records["fieldmap"]
        for target in columns:
            for other in receipt_rows:
                if other.get("状态") != EFFECTIVE or other.get("目标字段名") != target:
                    continue
                other["状态"] = VOID
                other["附注"] = (str(other.get("附注") or "") + f" 被 {case} 重审替换").strip()
                other["更新时间"] = now
            for row in field_rows:
                if row.get("status") != "已确认" or row.get("目标字段名") != target:
                    continue
                if row.get("办理号") == case:
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["附注"] = (str(row.get("附注") or "") + f" 被 {case} 重审替换").strip()
            reviewed.append({"目标字段名": target, "决定": "替换", "说明": note})
        for receipt in _receipts(case):
            remaining = [c for c in receipt.get("需重审的列", []) if c not in columns]
            receipt["需重审的列"] = remaining
            receipt["冲突"] = [c for c in receipt.get("冲突", []) if c.get("目标字段名") not in columns]
            receipt["状态"] = ACCEPTED if not remaining else NEEDS_REVIEW
            receipt["重审"] = {"决定": "替换", "列": columns, "说明": note, "时间": now}
            receipt["隔离"] = bool(remaining)
            receipt["更新时间"] = now
    with store.edit("maptrial"):
        for trial in store.rows("maptrial"):
            if trial.get("办理号") != case:
                continue
            remaining = [c for c in trial.get("需重审的列", []) if c not in columns]
            trial["需重审的列"] = remaining
            trial["状态"] = PENDING if not remaining else NEEDS_REVIEW
            trial["隔离"] = bool(remaining)
            if not remaining:
                report = store.find("report", int(trial.get("报告编号") or 0))
                if report is not None:
                    report["需重审的列"] = []
                    report["隔离"] = False
    view = case_view(case)
    remaining_columns = view["需重审的列"] if view else []
    return {
        "ok": not remaining_columns,
        "办理号": case,
        "状态": view["状态"] if view else ACCEPTED,
        "message": (
            f"已重审 {len(columns)} 个目标列，凭同一办理号继续"
            if not remaining_columns else f"仍有待重审列：{'、'.join(remaining_columns)}"
        ),
        "需重审的列": remaining_columns,
        "重审": reviewed,
        "回执": view["回执"] if view else [],
        "后续": (
            f"POST /api/fieldmap/receipts/{case}/confirm 确认生效"
            if not remaining_columns else None
        ),
    }


# ---------------------------------------------------------------- 试算确认与旧报告

def confirm_trial(trial_id: str | int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    text = str(trial_id)
    trial = next(
        (
            t for t in store.rows("maptrial")
            if str(t.get("试算编号")) == text or str(t.get("id")) == text
        ),
        None,
    )
    if trial is None:
        return {"ok": False, "message": f"试算 {trial_id} 不存在"}
    case = str(trial.get("办理号"))
    receipts = _receipts(case)
    if trial.get("状态") not in (PENDING, NEEDS_REVIEW):
        return {
            "ok": trial.get("状态") == "已确认",
            "办理号": case,
            "试算编号": trial.get("试算编号"),
            "状态": trial.get("状态"),
            "message": f"试算当前状态为{trial.get('状态')}",
        }
    columns = sorted({c for r in receipts for c in r.get("需重审的列", [])})
    if columns or trial.get("需重审的列"):
        columns = columns or trial.get("需重审的列", [])
        return {
            "ok": False,
            "conflict": True,
            "办理号": case,
            "试算编号": trial.get("试算编号"),
            "状态": NEEDS_REVIEW,
            "message": f"试算差异待重审，需重审的列：{'、'.join(columns)}；凭同一办理号重审后继续",
            "需重审的列": columns,
        }
    with store.edit("maptrial"):
        trial["状态"] = "已确认"
    report = store.find("report", int(trial.get("报告编号") or 0))
    if report is not None:
        with store.edit("report"):
            report["status"] = "已确认"
            report["pending"] = False
    confirmed = confirm_case(case)
    return {
        "ok": bool(confirmed.get("ok", True)),
        "办理号": case,
        "试算编号": trial.get("试算编号"),
        "状态": "已确认",
        "message": "试算已确认，映射已按回执生效",
        "报告编号": trial.get("报告编号"),
        "生效映射回执": confirmed.get("生效映射回执", []),
    }


def report_context(report_id: str | int) -> dict[str, Any]:
    """用旧报告核对它原来采用的源列与映射回执。"""
    try:
        numeric = int(report_id)
    except (TypeError, ValueError):
        return {"ok": False, "message": f"报告编号无效：{report_id}"}
    report = store.find("report", numeric)
    if report is None:
        return {"ok": False, "message": f"报告 {report_id} 不存在"}
    case = resolve_case(report.get("映射回执"))
    receipts = _receipts(case) if case else []
    source_columns = report.get("源列")
    if not source_columns and receipts:
        source_columns = ",".join(sorted({str(r.get("源字段名")) for r in receipts}))
    trial = next(
        (t for t in store.rows("maptrial") if str(t.get("报告编号")) == str(numeric)),
        None,
    )
    return {
        "ok": True,
        "报告": report,
        "报告编号": str(numeric),
        "任务编号": report.get("任务编号"),
        "源列": source_columns or "",
        "目标列": report.get("目标列", ""),
        "映射回执": case,
        "映射版本": report.get("映射版本"),
        "隔离": bool(report.get("隔离")),
        "需重审的列": report.get("需重审的列", []),
        "回执明细": [receipt_view(r) for r in receipts],
        "试算": _trial_view(trial) if trial else None,
        "核对": {
            "实际采用的源列": source_columns or "",
            "映射回执": case,
            "映射金额单位": [
                {
                    "目标字段名": r.get("目标字段名"),
                    "来源单位": r.get("来源单位"),
                    "目标单位": r.get("目标单位"),
                    "换算系数": r.get("换算系数"),
                }
                for r in receipts
            ],
        },
    }
