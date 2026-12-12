# 数据校验规则引擎

接收各数据源提交的校验任务，按规则集分配可过期的校验租约，核对校验报告与异常记录。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 字段映射导入与试算

字段映射可以整份文件导入，一次导入生成一个办理号。文件列：`源字段名`、`目标字段名`、`转换规则`，金额映射另需 `来源单位`、`目标单位`（可选 `默认值`）；也接受表头 `source`/`target`/`rule`/`source_unit`/`target_unit` 及 TSV、Markdown 表格。转换规则支持 `金额`（配合单位）、`分转元`、`divided by 100`、`原样` 等；单位取 `分/角/元`。无法识别的规则、缺失或未知单位会拒绝该行，不会按空值放行。

金额换算在试算中先按回执把来源值折算为目标单位，再计算阈值。例如来源 `900` 分、目标单位 `元`，按 `9` 元参与阈值判断。来源值无法换算时记为转换错误和异常行，不采用默认值代替；默认值只用于来源列为空的情况。

```sh
# 导入：返回预览回执，含办理号与金额单位
curl -X POST http://127.0.0.1:8000/api/fieldmap/import -H 'Content-Type: application/json' \
  -d '{"filename":"map.csv","content":"源字段名,目标字段名,转换规则,来源单位,目标单位\ntotal,total,金额,分,元"}'
# 受理、试算、重审、确认（均用同一办理号）
curl -X POST http://127.0.0.1:8000/api/fieldmap/receipts/{办理号}/submit
curl -X POST http://127.0.0.1:8000/api/fieldmap/receipts/{办理号}/trials -H 'Content-Type: application/json' \
  -d '{"rows":[{"total":"900"}],"rules":[{"规则名称":"金额下限","适用字段":"total","校验类型":"范围","阈值参数":"5"}]}'
curl -X POST http://127.0.0.1:8000/api/fieldmap/receipts/{办理号}/review -H 'Content-Type: application/json' \
  -d '{"decision":"replace","columns":["total"]}'
curl -X POST http://127.0.0.1:8000/api/fieldmap/receipts/{办理号}/confirm
# 旧报告核对来源列与映射回执
curl http://127.0.0.1:8000/api/fieldmap/reports/{报告编号}/context
```

同一目标列已有生效映射时，后到的预览确认不会覆盖它：确认返回需重审的列，试算结果标记为独立版本且报告处于待确认。重审可选 `replace`（替换原映射）或 `keep`（保留原映射、本提案作废）；处理后凭同一办理号继续，已存在的试算不会另开一轮。报告保存实际使用的源列、映射回执和金额单位，`GET /api/fieldmap/effective` 列出当前生效映射。

