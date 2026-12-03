# RAID4 块盘 API（两数据盘 + 一异或校验盘）

用 FastAPI 实现的块设备服务，本地文件模拟三块磁盘：`data0.img`、`data1.img`
为数据盘，`parity.img` 为异或校验盘，任意一条带恒满足
`data0 XOR data1 XOR parity = 0`。针对“录像盘频繁覆写少量字节、掉盘后仍要读回
已确认写入”的场景，提供按偏移的读写接口、全有或全无的崩溃原子性，以及缺任意
一块盘时的降级读取能力。

## 1. 数据布局与核心规则

- 每个数据盘含 `RAID4_NUM_STRIPES` 个片（slice），每片 `RAID4_STRIPE_SIZE` 字节。
- 逻辑地址空间把两片拼成一条带：逻辑片 `s` 位于条带 `s // 2`、数据盘 `s % 2`。
  逻辑容量 = `NUM_STRIPES × STRIPE_SIZE × 2`（默认 `64 × 4096 × 2 = 512 KiB`）。
- **每笔写入必须完整落在一个数据片内**，跨片写入返回 `400`；空写入、越界同样拒绝。
- **三盘齐全才接受写入**；缺盘时服务以降级模式启动，写请求返回 `409`，读仍可用。
- 同一条带的不同数据片可并发写入：条带级互斥只串行化真正冲突的事务，两个数据片
  的覆写互不覆盖，校验盘按事务顺序更新，两笔写入都生效且 XOR 恒等式保持成立。

## 2. 崩溃原子性：预写日志（WAL）

每个写事务使用**独立的日志文件** `journal-<txn>.log`（因此不同条带上的并发
事务永远不会共用或误删彼此的日志），严格按以下顺序执行（每步均 `fsync`）：

1. 追加 `BEGIN` + **整片新数据镜像** + **整条带新校验镜像** 到该事务的日志；
2. 追加 `COMMIT` —— 此刻起该覆写视为“已确认”；
3. 用镜像覆写数据片与校验条带（绝对镜像，幂等）；
4. 追加 `END` 并删除日志文件，事务结束。

重启恢复时扫描所有 `journal-*.log`：

| 日志状态 | 含义 | 恢复动作 |
| --- | --- | --- |
| 无 `COMMIT`（或尾部撕裂） | 未确认覆写，镜像文件尚未改动 | 删除日志，**整笔撤回** |
| 有 `COMMIT` 无 `END` | 已确认覆写，可能只落了部分镜像 | 按镜像**整笔重做**（幂等） |
| 有 `END` | 已完整应用 | 清理日志 |

缺盘同样能恢复：重做/撤回只访问在场的盘，缺失盘的写被跳过；由于写入的是满足
XOR 恒等式的完整镜像，任意两盘在场都能重构第三盘，恢复后恒等式依然成立。
日志按绝对镜像记录而非增量，天然支持并发与重复重做。

## 3. API

服务默认监听 `8000`，交互式文档在 `/docs`。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康/降级状态、在场与缺失盘、容量 |
| `GET /info` | 布局参数与状态汇总 |
| `GET /blocks?offset=&length=&format=raw\|json` | 按偏移读；`json` 返回 hex 与每段来源（`direct`/`reconstructed`） |
| `PUT /blocks?offset=` | 按偏移写；请求体为原始字节，或 JSON `{"hex": "..."}` |
| `GET /stripes/{id}` | 查看一条带三盘镜像与 `xor_consistent` 校验结果 |

错误约定：越界/跨片/空写 → `400`；缺盘写入 → `409`；两盘缺失无法重构 → `503`。

## 4. Docker Compose 启动

```bash
docker compose up -d --build
curl -s http://127.0.0.1:8000/health
# 写（两种等价形式）
curl -s -X PUT --data-binary 'hello' 'http://127.0.0.1:8000/blocks?offset=0'
curl -s -X PUT -H 'Content-Type: application/json' -d '{"hex":"cafebabe"}' \
  'http://127.0.0.1:8000/blocks?offset=64'
# 读
curl -s 'http://127.0.0.1:8000/blocks?offset=0&length=8&format=json'
```

镜像内附带两个工具：

- `tools/crash-inject.py --point before_commit|after_commit --offset N --data S`
  —— 执行一笔写入并在指定点 `os._exit(77)` 硬退出（无清理、无 atexit），模拟断电；
- `tools/rebuild-disk.py data0|data1|parity` —— 用两存活盘 XOR 重建缺失盘镜像。

## 5. 一键演示（复现并发写入与写一半停机缺盘）

```bash
# 有 Docker 的环境：完整容器化流程
demo/demo.sh docker

# 无 Docker 时用本地解释器跑同一套流程（本仓库即用此模式实测）
demo/demo.sh local
```

演示自动复现三组场景，并对每一步做断言：

- **场景 A 并发写入**：同一时刻向条带 0 的 data0、data1 各发一笔写，断言两笔都
  生效且 `xor_consistent = true`；
- **场景 B 已确认覆写**：停机 → 在 `COMMIT` 之后硬退出 → **依次移走 parity、
  data0、data1 各演练一次** → 缺盘重启，断言读到的是新数据、服务为 degraded、
  写请求被拒；随后 XOR 重建缺盘并恢复 healthy；
- **场景 C 未确认覆写**：停机 → 在 `COMMIT` 之前硬退出 → 移走任意一盘再启动，
  断言读到的仍是旧基线（整笔撤回）、日志被清理。

可用 `VICTIM=data0 demo/demo.sh local` 只演练某一块盘失效。

## 6. 测试

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q
```

共 21 个测试（见 `tests/`）：存储引擎单元测试（含两个真实子进程硬退出的崩溃
恢复用例、16 线程同片竞争、跨条带并发洪泛中途硬崩溃的恢复一致性、撕裂日志尾部、
逐盘移除读取）、真实 uvicorn + HTTP 的 API 测试（含并发写）、以及把
`demo.sh local` 完整跑一遍的端到端测试。

## 7. 实现状态与边界

**已实现并实测**

- 按偏移读写、单片边界校验、三盘齐全才写、缺盘降级读（XOR 重构）；
- 条带锁 + 事务锁 + 日志锁支持并发：同条带不同片两笔写均生效；
- WAL 提交/重做/撤回语义，`before_commit` 与 `after_commit` 两个硬退出点；
- 缺任意一盘后的重启恢复（重做与撤回均验证），以及缺盘重建工具；
- Docker Compose、容器健康检查、演示脚本与 17 项自动化测试。

**已知边界（未在本期范围内）**

- 仅容忍单盘缺失；两盘缺失时相关条带不可读（返回 `503`），符合 RAID4 的能力上限；
- 未实现在线重建 API（提供离线 `rebuild-disk.py`）；降级期间不接受写入；
- 镜像文件为稀疏文件，容量在启动时固定，不支持在线扩容；
- 崩溃注入依赖进程内钩子（`RAID4_CRASH_POINT`），用于确定性复现，生产路径不读取该变量。
