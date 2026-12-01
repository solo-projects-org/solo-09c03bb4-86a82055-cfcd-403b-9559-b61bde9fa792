# API 请求示例

基准地址：`http://127.0.0.1:8000`
所有时间均为 **UTC 整分钟 epoch 值**，停运区间含起点、不含终点 `[start_minute, end_minute)`。

固定清册（`GET /roster`）：

| 用户 | 馈线 |
| --- | --- |
| C1001 | F1, F2 |
| C1002 | F2, F3 |
| C1003 | F3 |

时间换算示例：`2026-11-30T23:40:00Z` →
`date -u -d '2026-11-30 23:40' +%s` 除以 60 取整 = **29934700**。

## 0. 接口总览

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/roster` | 固定清册 |
| POST | `/orders` | 报送/更正/撤销停运单（版本控制） |
| GET | `/reports` | 只读月报 |
| GET | `/orders` | 单据修订审计轨迹 |
| POST | `/evidence` | 按客户+UTC 月换报实测供电/断电区间（整份替换） |
| GET | `/evidence` | 查看当前生效的实测资料 |
| GET | `/reconciliation` | 实测资料与有效停运单的核对结果 |


## 1. 报送停运单

```bash
# 新建（revision 从 1 开始）
curl -s -X POST http://127.0.0.1:8000/orders \
  -H 'Content-Type: application/json' \
  -d '{
    "feeder_id": "F1",
    "order_no": "XM-F1",
    "revision": 1,
    "action": "active",
    "start_minute": 29934700,
    "end_minute":   29934750
  }'
```

更正（同单号同馈线、更大 revision、内容不同 → 受理并重算）：

```bash
curl -s -X POST http://127.0.0.1:8000/orders \
  -H 'Content-Type: application/json' \
  -d '{
    "feeder_id": "F1", "order_no": "XM-F1", "revision": 2,
    "action": "active",
    "start_minute": 29934700, "end_minute": 29934730
  }'
```

撤销（不带区间）：

```bash
curl -s -X POST http://127.0.0.1:8000/orders \
  -H 'Content-Type: application/json' \
  -d '{"feeder_id": "F1", "order_no": "XM-F1", "revision": 3, "action": "revoke"}'
```

返回：

```json
{
  "status": "accepted",
  "order_no": "XM-F1",
  "feeder_id": "F1",
  "revision": 2,
  "action": "active",
  "recalculated_customers": ["C1001"],
  "reports": [
    {"customer_id": "C1001", "month": "2026-11", "outage_minutes": 20, "outage_count": 1},
    {"customer_id": "C1001", "month": "2026-12", "outage_minutes": 30, "outage_count": 0}
  ]
}
```

重复报送（同版同文）返回 `"status": "duplicate"`，审计表只存一次；
旧版（`stale_revision`）与同版异文（`same_revision_conflict`）返回 HTTP 409。

## 2. 查询月报（只读已提交数据）

```bash
# 全部
curl -s http://127.0.0.1:8000/reports

# 按户
curl -s 'http://127.0.0.1:8000/reports?customer_id=C1001'

# 按 UTC 月
curl -s 'http://127.0.0.1:8000/reports?month=2026-11'

# 组合
curl -s 'http://127.0.0.1:8000/reports?customer_id=C1001&month=2026-11'
```

## 3. 审计与健康检查

```bash
curl -s http://127.0.0.1:8000/orders   # 全部已受理的单据修订（含撤销）
curl -s http://127.0.0.1:8000/roster
curl -s http://127.0.0.1:8000/health
```

## 4. 跨月场景（2026-11-30 23:40Z → 2026-12-01 00:30Z）

对 C1001 的两条馈线 F1、F2 各报一单（50 分钟，跨 UTC 月）：

```bash
for f in F1 F2; do
  curl -s -X POST http://127.0.0.1:8000/orders \
    -H 'Content-Type: application/json' \
    -d "{\"feeder_id\":\"$f\",\"order_no\":\"XM-$f\",\"revision\":1,
         \"action\":\"active\",
         \"start_minute\":29934700,\"end_minute\":29934750}"
done
curl -s 'http://127.0.0.1:8000/reports?customer_id=C1001'
# 2026-11: 20 分钟 / 1 次；2026-12: 30 分钟 / 0 次
```

## 5. 两条馈线交错改报（同一户 C1001）

```bash
B=$(python3 -c "from datetime import datetime,timezone;print(int(datetime(2026,8,15,12,tzinfo=timezone.utc).timestamp()//60))")
# rev1：F1、F2 同时停 12:00-13:00 → 60 分钟 / 1 次
for f in F1 F2; do
  curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
    -d "{\"feeder_id\":\"$f\",\"order_no\":\"TWIN-$f\",\"revision\":1,
         \"action\":\"active\",\"start_minute\":$B,\"end_minute\":$((B+60))}"
done
# 改 F1：12:20-13:00 → 交集 40 分钟
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d "{\"feeder_id\":\"F1\",\"order_no\":\"TWIN-F1\",\"revision\":2,
       \"action\":\"active\",\"start_minute\":$((B+20)),\"end_minute\":$((B+60))}"
# 再改 F2：12:40-13:10 → 交集 20 分钟
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d "{\"feeder_id\":\"F2\",\"order_no\":\"TWIN-F2\",\"revision\":2,
       \"action\":\"active\",\"start_minute\":$((B+40)),\"end_minute\":$((B+70))}"
# 撤销 F1 单据 → F2 单独仍可供电 → 0 分钟
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d '{"feeder_id":"F1","order_no":"TWIN-F1","revision":3,"action":"revoke"}'
```

完整可执行版本：`python demo/run_demo.py`（Part 1–3 覆盖上述流程；Part 4、Part 5 见第 6–8 节）。


## 6. 换报当月实测资料（整份替换）

`POST /evidence` 按「客户 + UTC 月」提交当月**已证实**的供电区间
（`powered_intervals`）和断电区间（`outage_intervals`）。两类区间互不重叠，
且必须完全落在该 UTC 月内；校验或写入失败整笔回滚，沿用上一份资料。
同内容重复提交返回 `status=unchanged`，不产生新版本。

```bash
# 2026-10-10 08:00Z 的 epoch 分钟
S=$(python3 -c "from datetime import datetime,timezone;print(int(datetime(2026,10,10,8,tzinfo=timezone.utc).timestamp()//60))")
curl -s -X POST http://127.0.0.1:8000/evidence \
  -H 'Content-Type: application/json' \
  -d "{
    \"customer_id\": \"C1003\",
    \"month\": \"2026-10\",
    \"powered_intervals\": [{\"start_minute\": $((S+10)), \"end_minute\": $((S+20))}],
    \"outage_intervals\":  [{\"start_minute\": $((S+30)), \"end_minute\": $((S+40))}]
  }"
```

返回：

```json
{
  "status": "accepted",
  "customer_id": "C1003",
  "month": "2026-10",
  "evidence_version": 1,
  "powered_intervals": [{"start_minute": 29860330, "end_minute": 29860340}],
  "outage_intervals":  [{"start_minute": 29860350, "end_minute": 29860360}]
}
```

再次换报即**替换整份资料**，版本号递增；想清空就提交两个空数组。
供电与断电区间重叠（HTTP 422）、区间跨月
（HTTP 422 `interval_outside_month`）、客户不在清册
（HTTP 422 `unknown_customer`）都会被拒绝，旧资料保持有效。

查看当前生效的一份：

```bash
curl -s 'http://127.0.0.1:8000/evidence?customer_id=C1003&month=2026-10'
# 从未提交返回 HTTP 404 no_evidence
```

## 7. 核对：实测 vs 单据推算的供电状态

`GET /reconciliation` 按清册接线规则（所有馈线同时落在**当前有效停运单**
区间内才算断电；只取每单最高修订号，不扫历史修订）推算单据侧状态，与
当月实测资料比对，返回三类区间：

- `ticket_outage_measured_supply`：单据判断电、实测判供电，
  `judged_outage_by="ticket"`；
- `measured_outage_ticket_supply`：实测判断电、单据判供电，
  `judged_outage_by="measurement"`；
- `evidence_gaps`：单据判断电但没有任何实测证据覆盖的待补证区间。

```bash
curl -s 'http://127.0.0.1:8000/reconciliation?customer_id=C1003&month=2026-10'
```

```json
{
  "customer_id": "C1003",
  "month": "2026-10",
  "evidence_version": 1,
  "ticket_outage_minutes": 60,
  "measured_powered_minutes": 10,
  "measured_outage_minutes": 10,
  "ticket_outage_measured_supply": [
    {"start_minute": 29860330, "end_minute": 29860340, "minutes": 10,
     "judged_outage_by": "ticket"}
  ],
  "measured_outage_ticket_supply": [],
  "evidence_gaps": [
    {"start_minute": 29860320, "end_minute": 29860330, "minutes": 10},
    {"start_minute": 29860340, "end_minute": 29860350, "minutes": 10},
    {"start_minute": 29860360, "end_minute": 29860380, "minutes": 20}
  ]
}
```

核对走 WAL 只读快照：换报、改单、撤销期间查询始终取自同一已提交状态。

## 8. 改单后月报合计相同、核对结果却变化（演示 Part 5）

C1001（F1、F2）在 2027-05 有两个互不相邻的 30 分钟槽位：
A=`12:00–12:30`、B=`13:00–13:30`。

```bash
B=$(python3 -c "from datetime import datetime,timezone;print(int(datetime(2027,5,15,12,tzinfo=timezone.utc).timestamp()//60))")
# F1 只盖槽位 A；F2 盖 A+B（一条连续区间）
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d "{\"feeder_id\":\"F1\",\"order_no\":\"MOVE-F1\",\"revision\":1,\"action\":\"active\",
       \"start_minute\":$B,\"end_minute\":$((B+30))}"
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d "{\"feeder_id\":\"F2\",\"order_no\":\"MOVE-F2\",\"revision\":1,\"action\":\"active\",
       \"start_minute\":$B,\"end_minute\":$((B+90))}"
# 交集只有槽位 A -> 月报 30 分钟 / 1 次；实测只在槽位 A 证实供电
curl -s -X POST http://127.0.0.1:8000/evidence -H 'Content-Type: application/json' \
  -d "{\"customer_id\":\"C1001\",\"month\":\"2027-05\",
       \"powered_intervals\":[{\"start_minute\":$B,\"end_minute\":$((B+30))}],
       \"outage_intervals\":[]}"
# 改单：把 F1 的 30 分钟从槽位 A 移到槽位 B
curl -s -X POST http://127.0.0.1:8000/orders -H 'Content-Type: application/json' \
  -d "{\"feeder_id\":\"F1\",\"order_no\":\"MOVE-F1\",\"revision\":2,\"action\":\"active\",
       \"start_minute\":$((B+60)),\"end_minute\":$((B+90))}"
# 月报仍是 30 分钟 / 1 次，但核对结果变为：槽位 A 矛盾消失，槽位 B 出现待补证
curl -s 'http://127.0.0.1:8000/reconciliation?customer_id=C1001&month=2027-05'
```
