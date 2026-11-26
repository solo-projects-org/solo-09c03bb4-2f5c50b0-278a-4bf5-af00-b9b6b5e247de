# 食品厂过敏原标签复查核查 API

用 FastAPI + SQLite 实现的厂内核查服务：导入批次原料过敏原、已印标签列项、加工流水和清洁验收流水；按全厂唯一流水号重放过敏原在“批次 ↔ 工位”之间的残留与转移，计算每批最后一道加工后的标签漏列项，并支持带乐观版号的验收补录/撤回。

## 1. 核算规则

- `events.seq` 是加工和验收共用的全厂唯一整数流水号，所有核算按 `seq` 升序。
- 首条流水前，每个工位的过敏原残留为空。
- 加工记录包含 `batch_no` 和 `station_code`。按需求语义，加工前任一边已有的过敏原，加工后以并集留在批次和工位两边：
  - `after = batch_before ∪ station_before`
  - `batch_state[B] = station_state[S] = after`
- 验收记录只影响该工位，且只清除该验收单显式列明的过敏原：
  - `station_state[S] = station_before - cleared_allergens`
  - 不清批次状态，也不清未列明项。
- 标签漏列项：取每批最后一道加工后的批次过敏原集合，减去标签已声明/可映射覆盖的过敏原。
- 补录或撤回后，从变更点沿两条可能的传播边重算：
  1. 同工位的下一条有效流水；
  2. 同批次的下一道加工。
  
  从被波及的加工继续沿这两条边扩散；不在可达集合内的加工记录跳过。回执给出 `affected_seqs` / `recomputed_seqs` 和 `skipped_process_seqs`。
- 所有成功变更都会：
  - 生成新版本号；
  - 写入该版本的完整验收流水快照 `acceptance_flow_item`；
  - 写入该版本的完整漏列名单 `missing_label_item`；
  - 写入变更回执；
  - 在同一个 `BEGIN IMMEDIATE` SQLite 事务中切换 `app_meta.current_version`。
- 请求必须携带所见版号 `expected_version`（也接受 `version` / `seen_version`）。版号过期返回 `409 version_conflict`，核算失败返回 `422 calculation_failed`；响应 `detail.current` 附带现行流水和名单，数据库继续提供旧版本。

## 2. 目录结构

```text
app/
  main.py          # FastAPI 路由和异常响应
  schemas.py       # 请求模型/版号别名
  services.py      # 事务、换版、定向重算、快照和回执
  domain.py        # 纯核算规则、过敏原/标签匹配、diff
  importer.py      # JSON -> SQLite 导入
  database.py      # SQLite 连接和 schema
data/seed.json     # 可试的跨工位示范数据
scripts/
  import_data.py   # 导入命令
  demo.sh          # curl 端到端演示
requests.http      # 可按顺序发送的一组 API 请求
tests/             # API 与“定向重算 == 全量重算”测试
Dockerfile
docker-compose.yml
```

## 3. Docker Compose 启动

```bash
docker compose up --build
```

启动后：

- API 根地址：<http://localhost:8000>
- Swagger：<http://localhost:8000/docs>
- 可下载的请求集：<http://localhost:8000/requests.http>
- 健康检查：<http://localhost:8000/health>

SQLite 数据库位于 Compose 命名卷 `factory-allergen-data` 中的 `/data/factory.db`。恢复示范数据：

```bash
curl -X POST http://localhost:8000/api/admin/reset
# 或删除卷并重启：docker compose down -v && docker compose up --build
```

## 4. 本地运行与测试

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

pytest -q
uvicorn app.main:app --reload --port 8000
```

也可用 CLI 导入自己的 JSON：

```bash
python scripts/import_data.py --input data/seed.json --db factory_allergen.db
```

## 5. 一组可试 API 请求

完整顺序请求见 [`requests.http`](./requests.http)，VS Code REST Client / JetBrains HTTP Client 可直接发送。终端版演示：

```bash
BASE_URL=http://localhost:8000 ./scripts/demo.sh
```

核心 curl：

```bash
# 现行版号、验收流水、漏列名单
curl -s http://localhost:8000/api/state | python3 -m json.tool

# 补录 seq=15：在 S1 的 seq=10 与 seq=20 之间清除 MILK
curl -s -X POST http://localhost:8000/api/acceptances \
  -H 'Content-Type: application/json' \
  -d '{
    "expected_version": 1,
    "seq": 15,
    "station_code": "S1",
    "cleared_allergens": ["MILK"],
    "note": "补录清洁验收"
  }' | python3 -m json.tool

# 携带旧版号 1 再写，返回 409 和现行 v2 快照
curl -i -X POST http://localhost:8000/api/acceptances \
  -H 'Content-Type: application/json' \
  -d '{"expected_version":1,"seq":16,"station_code":"S1","cleared_allergens":["MILK"]}'

# 撤回 seq=15，必须带补录后看到的版号 2
curl -s -X POST http://localhost:8000/api/acceptances/15/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"expected_version":2,"reason":"验收单号录错"}' | python3 -m json.tool
```

其他接口：

- `GET /api/recheck-list`：质检复查工作单。
- `GET /api/events`：全厂流水及每条流水后的批次/工位状态。
- `GET /api/batches`：批次原料、标签、最后加工结果和漏列项。
- `GET /api/acceptances?version=N` / `GET /api/missing-items?version=N`：旧版快照。
- `GET /api/versions` / `GET /api/versions/{n}`：换版历史和完整回执。
- `DELETE /api/acceptances/{seq}?expected_version=N`：REST 风格撤回。

## 6. 示范数据中的跨工位传播

初始流水：

| seq | 记录 | 核算结果 |
|---:|---|---|
| 10 | B-2601 在 S1 加工 | B-2601/S1：`{MILK}` |
| 20 | B-2602（原料 `EGG`）在 S1 加工 | B-2602/S1：`{EGG,MILK}` |
| 30 | B-2602 转到 S2 | B-2602/S2：`{EGG,MILK}` |
| 40 | B-2603（原料 `SOY`）在 S2 加工 | B-2603/S2：`{SOY,EGG,MILK}` |
| 50 | B-2604 在独立 S3 加工 | `{WHEAT}`，与 S1/S2 无关 |
| 60 | S1 班末验收清除 `EGG,MILK` | S1 清空 |

初始 v1 漏列项：

- `B-2602 / MILK`
- `B-2603 / EGG`
- `B-2603 / MILK`

补录 `seq=15` 的 S1 验收并清除 `MILK` 后：

- 定向重算：`[15, 20, 30, 40, 60]`
- 跳过加工：`[50]`
- 解除漏列：`B-2602/MILK`、`B-2603/MILK`
- 新增漏列：无
- 仍需复查：`B-2603/EGG`（因为 seq=15 只清 MILK，B-2602 的原料 EGG 仍会经 S1 → B-2602 → S2 传到 B-2603）

这覆盖了跨工位链路：`S1 清洁 → S1 加工 B-2602 → B-2602 转到 S2 → S2 加工 B-2603`。

撤回 `seq=15` 后：

- 定向重算：`[20, 30, 40, 60]`
- 跳过加工：`[50]`
- 新增回来：`B-2602/MILK`、`B-2603/MILK`
- 名单恢复为 v3，内容等同初始名单。

## 7. 实测结果

本环境已实际执行：

```text
PYTHONPATH=/workspace:/workspace/.pydeps python3 -m pytest -q /workspace/tests
....                                                                     [100%]
4 passed in 1.30s
```

测试覆盖：

1. 初始 SQLite 核算结果和流水排序；
2. HTTP 补录的跨工位影响链、新增/解除回执；
3. 过期版号返回 `409` 且不写入；
4. 核算失败返回 `422` 且现行版号/名单不变；
5. HTTP 撤回后漏列项恢复；
6. REST `DELETE` 撤回；
7. 多组补录/撤回后，定向重算状态与全量重算结果完全一致。

另外用固定随机种子跑过 30 次“任意空位补录 / 撤回已补录验收”的临时核对；每次变更后的定向 `event_state` 都与同一数据库上的全量重算逐行一致（该随机脚本未放入交付测试集）。

还实际启动过 Uvicorn（`127.0.0.1:8011`）并用 curl/`scripts/demo.sh` 验证：

```text
supplement 2 [15, 20, 30, 40, 60] [50]
resolved [('B-2602', 'MILK'), ('B-2603', 'MILK')]
missing  [('B-2603', 'EGG')]
stale    HTTP 409 version_conflict current_version=2
failure  HTTP 422 calculation_failed current_version=2
withdraw 3 [20, 30, 40, 60]
added    [('B-2602', 'MILK'), ('B-2603', 'MILK')]
```

`docker-compose.yml` 已用 PyYAML 解析校验；但当前交付沙箱没有 `docker` / `docker compose` 可执行程序，因此镜像 `docker compose up --build` 未在该沙箱内实际启动验证。Dockerfile 按标准 `python:3.12-slim + uvicorn` 单 worker 方式编写。

## 8. JSON 数据格式

最小结构如下，完整示例见 `data/seed.json`：

```json
{
  "allergens": [
    {"code": "MILK", "name": "乳", "aliases": ["牛乳", "牛奶"]}
  ],
  "batches": [
    {
      "batch_no": "B-001",
      "product_name": "示例产品",
      "raw_allergens": ["MILK"],
      "label_items": [
        {"text": "牛乳", "allergen_code": "MILK"}
      ]
    }
  ],
  "events": [
    {"seq": 10, "type": "process", "batch_no": "B-001", "station_code": "S1"},
    {"seq": 15, "type": "acceptance", "station_code": "S1", "cleared_allergens": ["MILK"]}
  ]
}
```

标签列项也支持纯字符串；导入和核算时会用过敏原代码、名称和别名做匹配。生产数据建议显式提供 `allergen_code`，避免自然语言别名误判。

## 9. 待补事项 / 上线前建议

- 增加认证、角色授权、操作签名和审计导出；当前为便于试调用，CORS 全开且 `/api/admin/reset` 默认开启，不应直接暴露到不受信网络。
- 当前是单 SQLite 文件和单 Uvicorn worker；多实例/高并发时建议迁移到 PostgreSQL，并保留同一套事务版号模型。
- 标签匹配目前是代码/别名/子串匹配；真实食品厂应维护标准过敏原字典、复合配料映射、“可能含有”提示和标签版本审批流。
- 尚未提供 CSV/Excel 上传和大批量导入任务；目前提供 JSON seed 与 CLI。
- 可进一步增加分页、按工位/批次筛选、复查状态流转、复检结果回填和通知/Webhook。
- 可在有 Docker 的环境补跑 `docker compose build` 与容器健康检查。
