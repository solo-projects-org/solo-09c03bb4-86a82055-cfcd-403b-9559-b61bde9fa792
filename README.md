# 配电网停运月报服务

按 **UTC 月**统计每户的停运分钟数与停运次数的 FastAPI + SQLite 服务。
支持停运单的报送、更正、撤销与版本控制，单据与月报在同一事务内原子生效；
另支持配电复核员按户按月换报**实测供电/断电证据**，并将实测结论与按清册
接线规则推算的单据侧状态逐分钟核对，输出矛盾区间与待补证区间。

## 需求对照

| 需求 | 实现 |
| --- | --- |
| 按 UTC 月查每户停运分钟/次数 | `GET /reports?customer_id=&month=`；月份按 UTC 边界切分（`app/engine.py`，自带公历换算，不依赖宿主时区库） |
| 固定清册，每户 1–2 条馈线，任一路可供电 | `app/seed.py`；只有**所有**馈线同时落在停运区间内才计时（区间按馈线求交集） |
| 停运单带馈线、单号、修订号，可更正/撤销 | `POST /orders`，`action=active|revoke`，`revision` 递增；撤销取该单最高版本状态 |
| 旧版退回 | `revision <= 已受理最大修订号` → HTTP 409 `stale_revision` |
| 同版异文退回 | 同 `(order_no, feeder_id, revision)` 但内容哈希不同 → HTTP 409 `same_revision_conflict` |
| 同版同文只记一次 | 内容哈希一致 → 返回 `status=duplicate`，不重复落库、不重算 |
| UTC 整分钟，含起点不含终点 | 时间为 epoch 整数分钟，区间 `[start_minute, end_minute)`，分钟数即差值 |
| 所有馈线同时停运才计时 | `engine.intersect_interval_lists` 对各馈线有效区间求交 |
| 连续停电算一次 | 区间合并时相邻（`[a,b)` 与 `[b,c)`）也合并，一个合并窗口计一次 |
| 跨月分月计分钟，次数归起始月 | `split_by_month` 按 UTC 月界切分；次数只计入窗口起点所在月 |
| 单据变更只重算该馈线用户 | 仅取 `customer_feeders` 中挂在该馈线上的户重算，响应中列出 `recalculated_customers` |
| 两条馈线同时改报、同一户均反映 | 每笔受理独立事务重算；演示 Part 2 覆盖 F1/F2 交错更正与撤销 |
| 单据与月报一同生效，失败沿用原数据 | 单连接 `BEGIN IMMEDIATE`，单据插入与月报 DELETE+INSERT 同事务，异常即回滚（测试 `test_failed_write_keeps_original_data`） |
| 重算期间可查询，只读已提交月报 | WAL 模式；查询走独立的 `mode=ro` 连接，永远只读到已提交快照（测试 `test_reads_always_see_committed_reports_during_recompute`） |
| 按客户 + UTC 月换报已证实的供电/断电区间 | `POST /evidence`；整份替换、版本号递增，时间沿用 epoch 整分钟、`[start, end)` |
| 供电与断电区间互不重叠，且落在当月 | Pydantic 保证区间合法；服务端在写事务内校验跨月（`interval_outside_month`）与重叠（`intervals_overlap`），失败回滚沿用上一份（测试 `test_failed_evidence_write_keeps_previous_filing`） |
| 同内容重复换报不产生新版本 | 内容一致返回 `status=unchanged`，不写库 |
| 核对沿用清册接线规则 | `GET /reconciliation` 复用 `engine.customer_outage_intervals`：所有馈线同时落在有效停运单内才算断电 |
| 实测与单据结论相反时列区间并标明哪边判断电 | `ticket_outage_measured_supply`（`judged_outage_by=ticket`）与 `measured_outage_ticket_supply`（`judged_outage_by=measurement`） |
| 无实测证据的区间单列待补证 | `evidence_gaps`：单据判断电但未被任何实测区间覆盖的分钟 |
| 核对期间可照常换报/改单/撤销，每次查询取同一已提交状态 | 写串行（共用写锁）；核对在单一只读连接的一个 WAL 快照内同时读取证据与单据（测试 `test_reconciliation_reads_one_committed_snapshot`） |
| 即使改单前后月报合计相同，也按当前有效停运单核对 | 核对每次实时由每单最高修订号推算；演示 Part 5 与 `test_reconciliation_reflects_order_revision_without_scanning_history` 覆盖合计相同、结论变化 |
| 核对不扫停运单历史修订 | 单据侧只 JOIN 每 `(order_no, feeder_id)` 的 `MAX(revision)`；历史修订留在审计表（测试 `test_reconciliation_ignores_superseded_order_revisions`） |

## 目录结构

```
app/
  engine.py    纯函数计算引擎：区间合并/交集、UTC 分月、月报、月份边界与核对分类
  models.py    Pydantic 请求/响应模型与内容指纹
  db.py        SQLite schema、版本规则、事务内重算、证据换报、只读核对查询
  seed.py      固定用户-馈线清册
  main.py      FastAPI 路由与错误处理
tests/         57 个 pytest 用例（引擎单测 + 端到端 API + 事务隔离 + 核对）
demo/
  run_demo.py     纯标准库演示脚本（跨月、交错改报、版本控制、证据换报与核对）
  API_REQUESTS.md 可复制的 curl 请求示例
Dockerfile / docker-compose.yml / requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# API: http://127.0.0.1:8000  （Swagger 文档: /docs）
# SQLite 数据持久化在命名卷 outage-data 的 /data/outage.db（WAL 模式）
```

## 本地运行（无 Docker 时）

```bash
python3 -m venv --without-pip .venv            # Debian 精简环境可能无 ensurepip
.venv/bin/python get-pip.py                    # 若虚拟环境内无 pip
.venv/bin/pip install -r requirements.txt
OUTAGE_DB_PATH=./data/outage.db .venv/bin/uvicorn app.main:app --port 8000
```

## 跑测试与演示

```bash
.venv/bin/python -m pytest tests/ -q          # 57 passed
.venv/bin/python demo/run_demo.py             # 服务已启动时，端到端演示（Part 1–5）
```

## 接口摘要

- `GET  /health` 健康检查
- `GET  /roster` 固定清册
- `POST /orders` 报送/更正/撤销停运单（返回状态、重算户、最新月报）
- `GET  /reports?customer_id=&month=` 只读月报（`month=YYYY-MM`，UTC）
- `GET  /orders` 已受理单据修订的审计轨迹（含撤销）
- `POST /evidence` 按客户 + UTC 月整份换报实测供电/断电区间（失败回滚沿用上一份）
- `GET  /evidence?customer_id=&month=` 当前生效的实测资料（无则 404）
- `GET  /reconciliation?customer_id=&month=` 核对：矛盾区间（标明哪边判断电）与待补证区间

## 关键设计说明

1. **有效状态取每单最高修订号**：重算与核对都只对每个 `(order_no, feeder_id)` 取
   `MAX(revision)`，`active` 保留区间、`revoke` 整体移除，历史修订保留在审计表但
   核对查询从不扫描。
2. **写串行、读无锁**：停运单写入与证据换报共用同一把应用级写锁并取
   `BEGIN IMMEDIATE`；WAL 下核对走独立只读连接，在单连接的单一快照内同时读取
   证据与单据，因此一次核对内两者必然来自同一已提交状态。
3. **证据整份替换**：每次受理生成新版本行 + 区间行，同事务提交；任何校验或写入
   异常整体回滚，旧版本继续生效。内容完全相同的重报返回 `unchanged`、不落库。
4. **核对三分类**：单据断电 ∩ 实测供电 → `ticket` 判断电矛盾；实测断电 ∩ 单据供电
   → `measurement` 判断电矛盾；单据断电减去全部实测区间并集 → 待补证。
5. **内容指纹**：对业务字段做规范化 JSON 后取 SHA-256，用于同版同文/异文判定，
   与接收时间等服务端字段无关。
6. **月份计算**：使用 Hinnant 公历算法在整数 epoch 分钟与年月日间换算，
   已用 `datetime(UTC)` 对拍测试覆盖；证据的月份边界同样由该算法给出。

## 已知限制 / 未完成

- 当前环境未安装 Docker，Compose 文件仅做了 YAML 结构静态校验，未实际
  `docker compose build` 运行；容器内启动命令与本地 uvicorn 命令一致。
- 清册为固定种子数据（`app/seed.py`），未提供运行时增删清册的接口。
- 月报只保留当前状态（按 `(customer_id, month)` 覆盖），历史版本在单据审计表
  中可追溯，但没有单独的月报历史快照表。
- 证据保留全部历史版本（审计需要），但只提供“当前生效一份”的查询接口，
  未提供按证据版本号回溯的接口。
