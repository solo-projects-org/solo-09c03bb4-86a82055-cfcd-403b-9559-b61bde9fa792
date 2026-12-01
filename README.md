# 配电网停运月报服务

按 **UTC 月**统计每户的停运分钟数与停运次数的 FastAPI + SQLite 服务。
支持停运单的报送、更正、撤销与版本控制，单据与月报在同一事务内原子生效。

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

## 目录结构

```
app/
  engine.py    纯函数计算引擎：区间合并/交集、UTC 分月、月报生成
  models.py    Pydantic 请求/响应模型与内容指纹
  db.py        SQLite schema、版本规则、事务内重算、只读查询
  seed.py      固定用户-馈线清册
  main.py      FastAPI 路由与错误处理
tests/         30 个 pytest 用例（引擎单测 + 端到端 API + 事务隔离）
demo/
  run_demo.py     纯标准库演示脚本（跨月、交错改报、版本控制）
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
python3 -m venv .venv
.venv/bin/python get-pip.py            # 若系统 Python 无 pip（Debian 精简环境）
.venv/bin/pip install -r requirements.txt
OUTAGE_DB_PATH=./data/outage.db .venv/bin/uvicorn app.main:app --port 8000
```

## 跑测试与演示

```bash
.venv/bin/python -m pytest tests/ -q          # 30 passed
.venv/bin/python demo/run_demo.py             # 服务已启动时，端到端演示
```

## 接口摘要

- `GET  /health` 健康检查
- `GET  /roster` 固定清册
- `POST /orders` 报送/更正/撤销停运单（返回状态、重算户、最新月报）
- `GET  /reports?customer_id=&month=` 只读月报（`month=YYYY-MM`，UTC）
- `GET  /orders` 已受理单据修订的审计轨迹（含撤销）

## 关键设计说明

1. **有效状态取每单最高修订号**：重算时对每个 `(order_no, feeder_id)` 取
   `MAX(revision)`，`active` 保留区间、`revoke` 整体移除，历史修订保留在审计表。
2. **写串行、读无锁**：应用级写锁 + `BEGIN IMMEDIATE` 串行化写入；WAL 下只读连接
   不阻塞写、也不会读到未提交的中间月报。
3. **内容指纹**：对业务字段做规范化 JSON 后取 SHA-256，用于同版同文/异文判定，
   与接收时间等服务端字段无关。
4. **月份计算**：使用 Hinnant 公历算法在整数 epoch 分钟与年月日间换算，
   已用 `datetime(UTC)` 对拍测试覆盖。

## 已知限制 / 未完成

- 当前环境未安装 Docker，Compose 文件仅做了 YAML 结构静态校验，未实际
  `docker compose build` 运行；容器内启动命令与本地 uvicorn 命令一致。
- 清册为固定种子数据（`app/seed.py`），未提供运行时增删清册的接口。
- 月报只保留当前状态（按 `(customer_id, month)` 覆盖），历史版本在单据审计表
  中可追溯，但没有单独的月报历史快照表。
