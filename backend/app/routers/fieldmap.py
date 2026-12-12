"""字段映射办理端点：文件导入、受理、小样试算、差异重审、生效确认和旧报告核对。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import mapping_ops
from app.store import store

router = APIRouter(prefix="/api/fieldmap", tags=["字段映射办理"])


class ImportPayload(BaseModel):
    content: str = Field(min_length=1, description="字段映射文件内容（CSV/TSV）")
    filename: str = Field(default="fieldmap.csv", description="文件名称")
    owner: str | None = Field(default=None, description="负责人")
    version: str | None = Field(default=None, description="生效版本")


class SubmitPayload(BaseModel):
    remark: str | None = None


class TrialPayload(BaseModel):
    rows: list[dict[str, Any]] = Field(default_factory=list, description="小样行")
    rules: list[dict[str, Any]] = Field(default_factory=list, description="试算规则")
    ruleset_id: int | None = Field(default=None, description="也可引用规则集")
    sample_name: str | None = None
    remark: str | None = None


class ReviewPayload(BaseModel):
    decision: str = Field(description="replace 替换 / keep 保留")
    columns: list[str] = Field(default_factory=list, description="需重审的目标列")
    remark: str | None = None


@router.post("/import", response_model=ActionResult)
def import_fieldmap(payload: ImportPayload) -> ActionResult:
    """从字段映射文件导入映射提案；返回带办理号和金额单位的导入回执。"""
    result = mapping_ops.import_content(
        payload.content.encode("utf-8"),
        filename=payload.filename,
        owner=payload.owner or "字段映射导入",
        version=payload.version or "1.0",
    )
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.get("/receipts", response_model=ActionResult)
def list_receipts(
    status: str | None = Query(default=None, description="按回执状态筛选"),
) -> ActionResult:
    """列出全部导入办理的映射回执。"""
    cases: dict[str, list[dict[str, Any]]] = {}
    for receipt in store.rows("mapreceipt"):
        cases.setdefault(str(receipt.get("办理号")), []).append(receipt)
    items = []
    for case in cases:
        view = mapping_ops.case_view(case)
        if view is None:
            continue
        if status and view.get("状态") != status:
            continue
        items.append(view)
    items.sort(key=lambda item: item.get("回执", [{}])[0].get("id") or 0, reverse=True)
    return ActionResult(ok=True, message=f"共 {len(items)} 个办理号", entry={"items": items, "total": len(items)})


@router.get("/effective", response_model=ActionResult)
def list_effective() -> ActionResult:
    """列出当前已生效的映射，含来源列与金额单位。"""
    rows = mapping_ops.effective_mappings()
    return ActionResult(ok=True, message=f"共 {len(rows)} 条生效映射", entry={"items": rows, "total": len(rows)})


@router.get("/receipts/{case}", response_model=ActionResult)
def get_receipt(case: str) -> ActionResult:
    """按办理号（或回执 ID、登记编号）查看受理回执、试算与需重审的列。"""
    resolved = mapping_ops.resolve_case(case)
    view = mapping_ops.case_view(resolved) if resolved else None
    if view is None:
        return ActionResult(ok=False, message=f"未找到办理号 {case} 的映射回执")
    return ActionResult(ok=True, message="映射回执", entry=view)


@router.post("/receipts/{case}/submit", response_model=ActionResult)
def submit_receipt(case: str, payload: SubmitPayload | None = None) -> ActionResult:
    """提交预览为正式受理，返回受理回执；已有生效映射时标注需重审的列。"""
    result = mapping_ops.submit_case(case)
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.post("/receipts/{case}/trials", response_model=ActionResult)
def run_trial(case: str, payload: TrialPayload) -> ActionResult:
    """用映射回执解析样本中的金额列，再计算阈值并生成试算报告。"""
    result = mapping_ops.start_trial(case, payload.model_dump(exclude_none=True))
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.get("/receipts/{case}/trials", response_model=ActionResult)
def list_trials(case: str) -> ActionResult:
    """列出该办理号下的试算轮次。"""
    resolved = mapping_ops.resolve_case(case)
    view = mapping_ops.case_view(resolved) if resolved else None
    if view is None:
        return ActionResult(ok=False, message=f"未找到办理号 {case} 的映射回执")
    return ActionResult(ok=True, message="试算记录", entry={"办理号": view["办理号"], "items": view["试算"]})


@router.post("/receipts/{case}/review", response_model=ActionResult)
def review_receipt(case: str, payload: ReviewPayload) -> ActionResult:
    """重审与已生效映射的差异：replace 替换生效映射，keep 保留原映射并作废本提案。"""
    result = mapping_ops.review_case(case, payload.model_dump(exclude_none=True))
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.post("/receipts/{case}/confirm", response_model=ActionResult)
def confirm_receipt(case: str) -> ActionResult:
    """确认映射生效；若目标列已被另一份映射占用则拒绝并给出需重审的列。"""
    result = mapping_ops.confirm_case(case)
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.get("/trials/{trial_id}", response_model=ActionResult)
def get_trial(trial_id: str) -> ActionResult:
    """查看单轮试算。"""
    trial = next(
        (
            t for t in store.rows("maptrial")
            if str(t.get("试算编号")) == str(trial_id) or str(t.get("id")) == str(trial_id)
        ),
        None,
    )
    if trial is None:
        return ActionResult(ok=False, message=f"试算 {trial_id} 不存在")
    return ActionResult(ok=True, message="试算记录", entry=mapping_ops._trial_view(trial))


@router.post("/trials/{trial_id}/confirm", response_model=ActionResult)
def confirm_trial(trial_id: str) -> ActionResult:
    """确认试算结果并让对应映射生效；存在待重审差异时拒绝。"""
    result = mapping_ops.confirm_trial(trial_id)
    return ActionResult(ok=bool(result.get("ok")), message=result.get("message", ""), entry=result)


@router.get("/reports/{report_id}/context", response_model=ActionResult)
def report_context(report_id: str) -> ActionResult:
    """用旧报告核对它原来采用的源列与映射回执。"""
    result = mapping_ops.report_context(report_id)
    return ActionResult(
        ok=bool(result.get("ok")),
        message=result.get("message") or "报告采用的映射来源",
        entry=result,
    )
