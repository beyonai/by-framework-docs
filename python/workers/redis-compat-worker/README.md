# redis-compat-worker

诊断型 Worker，用于验证 by-framework 在 **单机 Redis (standalone)** 与
**集群 Redis (cluster)** 两种部署形态下，行为是否一致。

收到任意 `redis-compat-agent` 命令后，会依次跑一组探针并把每一项的
PASS/FAIL 通过 `emit_chunk` 实时推送出来，最终返回一份结构化报告：

1. 汇报当前生效的 Redis 部署形态（standalone/cluster）、Key Schema 版本、实际连接节点
2. `PING` 基础连通性
3. 基础数据结构读写：`STRING` / `HASH` / `LIST` / `ZSET`（单 Key，两种模式下恒定成功）
4. `STREAM` + `Consumer Group`：`XADD` / `XGROUP CREATE` / `XREADGROUP` / `XACK`
   （GatewayWorker 消费控制流所依赖的原语）
5. 同槽位事务：两个共享 Cluster Hash Tag 的 Key 做 `MULTI/EXEC`，两种模式下恒定成功
6. 跨槽位事务（仅作现象汇报，不计入失败）：两个互不相关的 Key 做 `MULTI/EXEC`。
   单机模式下应成功；集群模式下预期抛出 `CrossSlotTransactionError`，
   这正是 SDK 引入 `REDIS_KEY_SCHEMA_VERSION=v2`（Key 加 Hash Tag）的原因
7. SDK Key 规范：`task_group` / `task_group_results`（scatter-gather 记账用的 Hash Key）
8. SDK Key 规范：`session_data_stream`（`emit_chunk` 实际落地的 Stream Key）
9. SDK Key 规范：`WorkerRegistry.get_all_workers()`（全局 Set 索引 + 每个 Worker 的
   Hash-Tag 化子 Key 的多 Key 扇出读取）

所有探针使用本次运行专属的随机 Key，并在结束时尽力清理，不会在被测 Redis
上留下垃圾数据。

## 用法

Redis 连接信息不通过 `.env` / 环境变量配置，而是直接写在 `main.py` 文件末尾，
方便在同一处对比两种部署形态的配置：

```bash
cd python/workers/redis-compat-worker
uv run main.py   # 先用默认的 standalone 配置跑一遍
```

用任意网关客户端向 `redis-compat-agent` 发送一条消息即可触发一轮检查，
终端与 Worker 日志会打印每一项探针的结果，返回值里也包含完整的
`results` 列表，方便对比单机跑一遍、集群跑一遍的差异。

## 切换单机 / 集群

编辑 `main.py` 文件末尾的三处：

- `REDIS_DEPLOYMENT`：改成 `"standalone"` 或 `"cluster"`。
- `STANDALONE_REDIS`：单机模式下的 host/port/db/username/password。
- `CLUSTER_REDIS`：集群模式下的 `nodes`（`(host, port)` 列表）/username/password，
  按你实际的 Redis Cluster 节点列表填写。

两种模式的连接参数都是显式传给 `run_worker(...)` 的字面量，不依赖
`REDIS_MODE` / `REDIS_CLUSTER_NODES` 等环境变量。唯一的例外是
`REDIS_KEY_SCHEMA_VERSION`：切到集群模式时代码会自动把它设为 `v2`
（`os.environ["REDIS_KEY_SCHEMA_VERSION"] = "v2"`），因为 SDK 目前没有为
这一项开放独立的 `run_worker` 参数（v1 的 Key 没有 Hash Tag，多 Key 命令
在集群下会触发 `CROSSSLOT`，详见
`by_framework.common.constants.get_key_schema_version` /
`by_framework.common.redis_client.init_redis`）。

详见 `by-framework-python` 的
`src/by_framework/common/config.py` / `redis_client.py` / `constants.py`
/ `worker/app.py`（`run_worker` 的 `redis_mode` / `redis_cluster_nodes` 参数）。
