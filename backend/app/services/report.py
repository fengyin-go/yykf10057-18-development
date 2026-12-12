"""校验报告领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：report(生成校验报告) → 汇总规则执行结果。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReportService(BaseModuleService):
    MODULE = "report"
    ENTITY = "校验报告"
    OPERATION_TERM = "签收报告"
    ACTION_HOLD = None
    LIST_FIELDS = ["任务编号", "校验行数", "通过行数", "异常行数", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["任务编号", "校验行数", "通过行数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签收报告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def generate_pipeline_report(
        self,
        task_ref: str,
        rule_results: list[dict[str, Any]],
        *,
        status: str = "已确认",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """根据管道规则执行结果生成校验报告；metadata 记录源列与映射回执。"""
        total = len(rule_results)
        passed = sum(1 for r in rule_results if r.get("passed"))
        failed = total - passed
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            report = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "任务编号": task_ref,
                "校验行数": str(total),
                "通过行数": str(passed),
                "异常行数": str(failed),
                "登记编号": f"RPT-{task_ref}",
                "负责人": "pipeline",
                "生效版本": "1.0",
                "附注": f"管道生成: 通过{passed}/{total}",
                "status": status,
                "pending": status != "已确认",
                "abnormal": failed > 0,
            }
            if metadata:
                report.update(metadata)
            rows.append(report)
            return {"ok": True, "report": report, "passed": passed, "failed": failed}
