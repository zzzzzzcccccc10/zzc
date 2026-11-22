# P1-A1 v14 failclosed 修复候选

- 基线：v14 `91514773b2f04bcb83c20e8a1daaa6cfc359a475`
- 状态：**候选，未部署、未重启、未改线上**
- 用途：修复 PENDING 3 的 fail-open（`has_marker` 等异常时未 stop，继续发送未清洗文本）

## 改动

- `guard` 统一异常边界：读取结果、链遍历、`comp.text`、`has_marker`、`parse_invokes`、`finalize_text`、链更新全部在同一个 `try` 内；
- 普通 `Exception` → `_stop`；
- `asyncio.CancelledError` → 先 `_stop`，再 `raise`；
- 非 `CancelledError` 的 `BaseException` → 先 `_stop`，再 `raise`（不静默吞）；
- `_stop` 内部失败改为 warning，不静默 `pass`；
- `save_proposal` 异常：记 warning，继续 `finalize_text`。

## 测试

- 新增 `snapshot/测试/test_failclosed_v14.py`：**27 项，ALL PASS**（含双重故障、KeyboardInterrupt 集成）；
- v14 原 204 项回归：ALL PASS；
- 日志：`test-log-failclosed.txt`、`test-log-204.txt`；diff：`fix.diff`。

## 复现

```bash
docker exec -w /AstrBot -e PYTHONPATH=/AstrBot -e RB_DIR=/tmp/rbtest_fc14 \
  astrbot python3 -u /tmp/rbtest_fc14/test_failclosed_v14.py
```

## 边界

- 真实 `ResultDecorateStage` + 假事件/假发送端；不是真实 QQ/模型 E2E；
- 核心 `ResultDecorateStage` 仍会捕获 `BaseException`，取消传播被核心截断是已知边界；
- **双重故障边界**：若清链与 `stop_event` 均失败，不能宣称绝对 fail-closed。当前用例覆盖“`stop_event` 失败、清链成功 → 无出站”，未覆盖两者同时失败；
- v6 快照与 v14 基准提交均未改动。
