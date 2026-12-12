"""字段映射领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
导入回执的确认动作统一交给办理号流程，避免绕过冲突与重审判定。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class FieldmapService(BaseModuleService):
    MODULE = "fieldmap"
    ENTITY = "字段映射"
    OPERATION_TERM = "确认映射"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "源字段名", "目标字段名", "转换规则", "默认值", "来源单位", "目标单位", "换算系数",
        "登记编号", "负责人", "生效版本", "附注",
    ]
    REQUIRED_FIELDS = ["源字段名", "目标字段名", "转换规则"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认映射": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return super()._run_action(entry_id, action)
        case = entry.get("办理号")
        if not case or action != "确认映射":
            return super()._run_action(entry_id, action)

        from app.services import mapping_ops

        result = mapping_ops.confirm_case(str(case))
        entry = store.find(self.MODULE, entry_id) or entry
        if not result.get("ok"):
            reason = result.get("message", "不能确认")
            return None, reason
        return entry, f"{self.ENTITY}已确认生效（办理号 {case}）"
