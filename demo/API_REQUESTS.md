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

完整可执行版本：`python3 demo/run_demo.py`。
