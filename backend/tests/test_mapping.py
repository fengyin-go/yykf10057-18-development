"""字段映射导入与隔离试算的契约测试，使用独立数据库。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services import mapping_ops


def fieldmap_file(*rows: str) -> bytes:
    header = "源字段名,目标字段名,转换规则,来源单位,目标单位"
    return "\n".join([header, *rows]).encode("utf-8")


class MappingOpsTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3")})
        )
        import app.store as store_module

        self.store = store_module.Store()
        patcher = patch.object(store_module, "store", self.store)
        self.enterContext(patcher)
        for module in ("app.services.mapping_ops", "app.services.fieldmap",
                       "app.services.report", "app.services.anomaly"):
            self.enterContext(patch(f"{module}.store", self.store))

    def import_map(self, *rows: str) -> str:
        result = mapping_ops.import_content(fieldmap_file(*rows), filename="map.csv")
        self.assertTrue(result["ok"], result)
        return result["办理号"]

    def run_trial(self, case: str, column: str, value: str, threshold: str = "5"):
        return mapping_ops.start_trial(case, {
            "rows": [{column: value}],
            "rules": [{"规则名称": "range", "适用字段": "total", "校验类型": "范围", "阈值参数": threshold}],
        })

    def test_import_receipt_records_amount_unit(self):
        case = self.import_map("total,total,金额,分,元")
        view = mapping_ops.case_view(case)
        receipt = view["回执"][0]
        self.assertEqual(receipt["映射回执"]["金额单位"], {"来源单位": "分", "目标单位": "元", "换算系数": "0.01"})
        self.assertEqual(receipt["状态"], "预览")
        self.assertEqual(view["可用动作"], ["submit", "trial"])

    def test_invalid_conversion_rows_are_rejected_not_blanked(self):
        result = mapping_ops.import_content(
            fieldmap_file("total,total,金额,,元", "paid,total,金额,分,元"), filename="map.csv"
        )
        self.assertEqual(result["提案数"], 1)
        self.assertEqual(result["拒绝数"], 1)
        self.assertIn("来源单位", result["拒绝"][0]["错误"])

    def test_trial_converts_amount_before_threshold(self):
        case = self.import_map("total,total,金额,分,元")
        trial = self.run_trial(case, "total", "900")
        self.assertTrue(trial["ok"], trial)
        self.assertEqual(trial["报告"]["通过行数"], "1")
        # 900 分 = 9 元 通过阈值 5；400 分 = 4 元 不通过
        separate = self.import_map("total,total,金额,分,元", "paid,total_alt,金额,分,元")
        low = mapping_ops.start_trial(separate, {
            "rows": [{"total": "400"}],
            "rules": [{"规则名称": "range", "适用字段": "total", "校验类型": "范围", "阈值参数": "5"}],
        })
        self.assertEqual(low["报告"]["异常行数"], "1")
        duplicate = self.run_trial(case, "total", "900")
        self.assertTrue(duplicate.get("重复"))
        self.assertEqual(duplicate["试算编号"], trial["试算编号"])

    def test_conversion_error_is_an_anomaly_not_a_default(self):
        case = self.import_map("amt,total,金额,分,元")
        trial = mapping_ops.start_trial(case, {
            "rows": [{"amt": "not-a-number"}],
            "rules": [{"规则名称": "range", "适用字段": "total", "校验类型": "范围", "阈值参数": "1"}],
        })
        self.assertEqual(trial["转换错误"], 1)
        self.assertEqual(trial["报告"]["异常行数"], "1")
        self.assertEqual(trial["报告"]["通过行数"], "0")

    def test_conflicting_confirmation_is_blocked_and_needs_review(self):
        other = self.import_map("paid,total,金额,元,元")
        self.assertTrue(mapping_ops.confirm_case(other)["ok"])
        case = self.import_map("total,total,金额,分,元")
        submitted = mapping_ops.submit_case(case)
        self.assertEqual(submitted["需重审的列"], ["total"])
        blocked = mapping_ops.confirm_case(case)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["需重审的列"], ["total"])
        self.assertEqual(mapping_ops.case_view(other)["状态"], "已生效")
        # 受理回执可用于隔离试算，并在报告中关联源列与回执
        trial = self.run_trial(case, "total", "900")
        self.assertTrue(trial["试算"]["隔离"])
        self.assertEqual(trial["源列"], "total")
        context = mapping_ops.report_context(trial["报告编号"])
        self.assertEqual(context["映射回执"], case)
        self.assertEqual(context["源列"], "total")
        # 重审替换后凭同一办理号继续，不另开试算
        again = self.run_trial(case, "total", "900")
        self.assertTrue(again.get("重复"))
        self.assertEqual(again["试算编号"], trial["试算编号"])
        self.assertEqual(again["试算"]["状态"], "需重审")
        review = mapping_ops.review_case(case, {"决定": "替换", "列": ["total"]})
        self.assertTrue(review["ok"])
        self.assertEqual(mapping_ops.case_view(other)["状态"], "已失效")
        confirmed = mapping_ops.confirm_case(case)
        self.assertTrue(confirmed["ok"])
        self.assertEqual(confirmed["金额单位"][0]["换算系数"], "0.01")

    def test_keep_decision_preserves_existing_mapping(self):
        other = self.import_map("paid,total,金额,元,元")
        mapping_ops.confirm_case(other)
        case = self.import_map("total,total,金额,分,元")
        trial = self.run_trial(case, "total", "900")
        self.assertTrue(trial["试算"]["隔离"])
        review = mapping_ops.review_case(case, {"决定": "保留"})
        self.assertTrue(review["ok"])
        self.assertEqual(mapping_ops.case_view(other)["状态"], "已生效")
        self.assertEqual(mapping_ops.case_view(case)["状态"], "已失效")
        effective = mapping_ops.effective_mappings()
        self.assertIn(("paid", "total"), {(m["源字段名"], m["目标字段名"]) for m in effective})


if __name__ == "__main__":
    unittest.main()
