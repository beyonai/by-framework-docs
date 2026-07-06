# Redis Cluster 与 Key Schema 迁移

本文说明 Python、Java、TypeScript 三个 SDK 在 Redis 单机/集群模式下的统一配置，以及 `REDIS_KEY_SCHEMA_VERSION=v2` 对物理 Redis key 的影响。

## 单机与集群模式

三个 SDK 应使用同一组 Redis 环境变量，避免混合语言部署时连接到不同的 Redis 拓扑。

| 环境变量 | 说明 |
| --- | --- |
| `REDIS_MODE` | Redis 连接模式。`standalone` 表示单机 Redis，`cluster` 表示 Redis Cluster。 |
| `REDIS_HOST` | 单机模式下的 Redis host。 |
| `REDIS_PORT` | 单机模式下的 Redis port。 |
| `REDIS_PASSWORD` | Redis 密码。 |
| `REDIS_CLUSTER_NODES` | 集群模式下的节点列表，建议使用逗号分隔的 `host:port` 列表。 |
| `REDIS_KEY_SCHEMA_VERSION` | Redis key schema 版本。默认保持 `v1`，需要集群安全 key 时设置为 `v2`。 |

单机部署可以继续使用现有配置：

```bash
REDIS_MODE=standalone
REDIS_HOST=localhost
REDIS_PORT=6379
```

集群部署需要显式列出集群节点：

```bash
REDIS_MODE=cluster
REDIS_CLUSTER_NODES=redis-1:6379,redis-2:6379,redis-3:6379
REDIS_KEY_SCHEMA_VERSION=v2
```

## v2 key schema 的物理变化

`REDIS_KEY_SCHEMA_VERSION=v2` 会改变 Redis 中实际写入的 key 名称。它不是只改变 SDK 配置层。

v2 有两个核心变化：

1. 所有 key 增加 `byai_gateway:v2:` 前缀。
2. 属于同一逻辑实体的 key 使用 Redis Cluster hash tag，让需要一起读写的 key 落在同一个 slot。

例如，同一 session 的数据流、consumer checkpoint、registry key 会共享 session ID hash tag；同一 worker 的控制流、锁、在线租约、状态、执行索引等 key 会共享 worker ID hash tag。

全局索引 key 不加 hash tag，例如 known workers、admin workers、service discovery services 这类跨实体集合。

需要共享 hash tag 的实体组包括：

| 实体组 | 典型 key |
| --- | --- |
| session | data stream、consumer checkpoint、session registry |
| worker | ctrl stream、lock、online lease、status、execution indexes |
| task group | task group main key、result key |
| agent type | members、denied |
| service discovery | active instances、instance details |
| trace | trace meta、trace spans |

`v1` 和 `v2` 的物理 key 名称不兼容。即使代码和配置表面保持向后兼容，已写入 Redis 的 `v1` 数据也不会自动变成 `v2` 数据。

## Trace 命名空间统一

旧版本中，Python/Java 和 TypeScript 的 trace key 命名空间不一致：

- Python/Java 使用 `by_framework:trace:*`
- TypeScript 使用 `byai_gateway:trace:{id}:meta` / `byai_gateway:trace:{id}:spans`

v2 统一为：

```text
byai_gateway:v2:trace:{trace_id}
byai_gateway:v2:trace:spans:{trace_id}
```

迁移期间，已有的跨语言 trace 查询工具需要同时考虑旧格式和新格式。切换到 v2 后，新的跨语言查询应以统一后的 `byai_gateway:v2:trace:*` 格式为准。

## 迁移方案

### 方案一：维护窗口重建

适合可以短暂停机、数据可重放或可重建的系统。

步骤通常是：

1. 停止所有 worker 和 client。
2. 清理或归档旧的 v1 Redis 数据。
3. 将所有语言 SDK 升级到支持 v2 的兼容版本。
4. 统一设置 `REDIS_KEY_SCHEMA_VERSION=v2`。
5. 重启所有 worker 和 client。

优点是实现简单、风险边界清楚。缺点是需要维护窗口，并且要求业务能接受重建或重放。

### 方案二：双写迁移

适合无法停机、需要灰度迁移的系统。

做法是让迁移期服务同时写入 v1 和 v2 key，再逐步把读流量切到 v2。确认 v2 数据完整后，再停止 v1 写入并清理旧数据。

优点是停机时间短。缺点是实现和验证成本高，需要明确处理双写失败、读写切换顺序、旧数据清理和回滚策略。

## 混合语言部署要求

如果 Java worker、Python client、TypeScript worker 等多个语言 SDK 共享同一个 Redis，必须同时满足：

- 所有参与方使用兼容的 SDK 版本。
- 所有参与方使用相同的 `REDIS_KEY_SCHEMA_VERSION`。
- 所有参与方对 `REDIS_MODE` 和 Redis 连接参数的配置一致。

如果一部分服务使用 v1，另一部分服务使用 v2，它们会写入不同的物理 key，表现为互相看不到 worker、session、task group 或 trace 数据。

迁移前应先确认所有语言 SDK 已实现相同的 v2 key matrix，再统一切换配置。
