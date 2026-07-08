"""
Redis Compatibility Probe Worker for by-framework-samples.

Purpose: exercise the Redis primitives that by-framework relies on (basic
data structures, Streams + Consumer Groups, same-slot vs. cross-slot
multi-key transactions, and the SDK's own key-naming patterns such as
session_data_stream / task_group / registry) and report PASS/FAIL for each,
so that switching between "standalone" and "cluster" Redis deployments (see
REDIS_DEPLOYMENT at the bottom of this file) surfaces compatibility gaps
immediately instead of failing silently deep inside the framework.

Redis connection settings are configured directly in code (see
STANDALONE_REDIS / CLUSTER_REDIS below) rather than via REDIS_* environment
variables, so both deployment shapes are adapted for explicitly and
visibly in one place.
"""

import os
import time
import uuid
from typing import Any, Dict, List, Literal

from by_framework.common.constants import RedisKeys, get_key_schema_version
from by_framework.core.protocol.commands import GatewayCommand
from by_framework.worker import AgentContext, GatewayWorker, run_worker
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import CrossSlotTransactionError


class RedisCompatWorker(GatewayWorker):
    """
    验证 by-framework 在 Redis 单机 (standalone) 与集群 (cluster) 两种部署
    形态下行为一致性的诊断 Worker。

    收到任意命令后，依次跑一组读写探针并汇总每一项的 PASS/FAIL：
    基础数据结构、Stream + Consumer Group、同槽位/跨槽位的 MULTI/EXEC
    事务，以及 SDK 内建的 Key 命名规范（session_data_stream / task_group /
    registry）。所有探针都使用本次运行专属的随机 Key，并在结束时尽力清理。
    """

    def get_agent_types(self) -> List[str]:
        return ["redis-compat-agent"]

    async def process_command(
        self, command: GatewayCommand, context: AgentContext
    ) -> Any:
        redis = context.redis
        run_id = uuid.uuid4().hex[:8]
        results: List[Dict[str, Any]] = []
        cleanup_keys: List[str] = []

        async def run_check(name: str, coro) -> None:
            started = time.monotonic()
            try:
                detail = await coro
                results.append(
                    {
                        "name": name,
                        "ok": True,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "detail": detail,
                    }
                )
            except Exception as e:  # pylint: disable=broad-exception-caught
                results.append(
                    {
                        "name": name,
                        "ok": False,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                        "error": f"{type(e).__name__}: {e}",
                    }
                )
            outcome = results[-1]
            mark = "PASS" if outcome["ok"] else "FAIL"
            tail = outcome.get("detail") or outcome.get("error") or ""
            await context.emit_chunk(
                f"[{mark}] {name} ({outcome['elapsed_ms']}ms) {tail}\n"
            )

        # ------------------------------------------------------------- #
        # 0. 汇报本次运行实际生效的 Redis 配置
        #
        # 直接从连接对象的实际类型判断，而不是重新读取一遍配置来源：
        # Redis 部署形态现在由 __main__ 里的显式代码参数决定（不再是
        # REDIS_MODE 等环境变量），如果这里改成重新解析配置来源，遇到
        # 显式传参时会汇报出错误的模式。
        # ------------------------------------------------------------- #
        if isinstance(redis, RedisCluster):
            mode = "cluster"
            nodes = sorted((n.host, n.port) for n in redis.get_nodes())
        else:
            mode = "standalone"
            conn_kwargs = redis.get_connection_kwargs()
            nodes = [(conn_kwargs.get("host"), conn_kwargs.get("port"))]
        await context.emit_chunk(
            f"Redis mode={mode} "
            f"key_schema_version={get_key_schema_version()} "
            f"nodes={nodes}\n\n"
        )

        # ------------------------------------------------------------- #
        # 1. 基础连通性
        # ------------------------------------------------------------- #
        await run_check("PING", redis.ping())

        # ------------------------------------------------------------- #
        # 2. 基础数据结构（单 Key，标准模式与集群模式下都应恒定成功）
        # ------------------------------------------------------------- #
        async def _string_roundtrip():
            key = f"byai_gateway:redis_compat_test:{{{run_id}}}:string"
            cleanup_keys.append(key)
            await redis.set(key, "ok", ex=60)
            value = await redis.get(key)
            assert value == "ok", f"unexpected value: {value!r}"

        await run_check("STRING SET/GET", _string_roundtrip())

        async def _hash_roundtrip():
            key = f"byai_gateway:redis_compat_test:{{{run_id}}}:hash"
            cleanup_keys.append(key)
            await redis.hset(key, mapping={"a": "1", "b": "2"})
            value = await redis.hgetall(key)
            assert value.get("a") == "1" and value.get("b") == "2", value

        await run_check("HASH HSET/HGETALL", _hash_roundtrip())

        async def _list_roundtrip():
            key = f"byai_gateway:redis_compat_test:{{{run_id}}}:list"
            cleanup_keys.append(key)
            await redis.rpush(key, "x", "y", "z")
            value = await redis.lrange(key, 0, -1)
            assert value == ["x", "y", "z"], value

        await run_check("LIST RPUSH/LRANGE", _list_roundtrip())

        async def _zset_roundtrip():
            key = f"byai_gateway:redis_compat_test:{{{run_id}}}:zset"
            cleanup_keys.append(key)
            await redis.zadd(key, {"m1": 1, "m2": 2})
            value = await redis.zrange(key, 0, -1)
            assert value == ["m1", "m2"], value

        await run_check("ZSET ZADD/ZRANGE", _zset_roundtrip())

        # ------------------------------------------------------------- #
        # 3. Stream + Consumer Group（GatewayWorker 消费控制流所依赖的原语）
        # ------------------------------------------------------------- #
        stream_key = f"byai_gateway:redis_compat_test:{{{run_id}}}:stream"
        cleanup_keys.append(stream_key)
        group_name = "redis_compat_probe_group"

        async def _stream_and_consumer_group():
            entry_id = await redis.xadd(stream_key, {"payload": "hello"})
            length = await redis.xlen(stream_key)
            assert length == 1, f"unexpected xlen: {length}"

            await redis.xgroup_create(stream_key, group_name, id="0")
            read = await redis.xreadgroup(
                group_name, "probe-consumer", {stream_key: ">"}, count=10
            )
            assert read, "xreadgroup returned no entries"
            await redis.xack(stream_key, group_name, entry_id)
            await redis.xgroup_destroy(stream_key, group_name)

        await run_check(
            "STREAM XADD/XGROUP/XREADGROUP/XACK", _stream_and_consumer_group()
        )

        # ------------------------------------------------------------- #
        # 4. 同槽位事务：两个共享 Cluster Hash Tag 的 Key 应恒定成功
        # ------------------------------------------------------------- #
        async def _same_slot_transaction():
            key_a = f"byai_gateway:redis_compat_test:{{{run_id}}}:txn_a"
            key_b = f"byai_gateway:redis_compat_test:{{{run_id}}}:txn_b"
            cleanup_keys.extend([key_a, key_b])
            async with redis.pipeline(transaction=True) as pipe:
                pipe.set(key_a, "1")
                pipe.set(key_b, "2")
                await pipe.execute()

        await run_check(
            "MULTI/EXEC same-slot (hash-tagged keys)", _same_slot_transaction()
        )

        # ------------------------------------------------------------- #
        # 5. 跨槽位事务：两个互不相关的 Key 在集群模式下预期会被拒绝
        #    (CrossSlotTransactionError)，这正是 v1/v2 Key Schema 迁移要
        #    解决的问题；单机模式下则应恒定成功。这里只如实汇报现象，不当
        #    作失败处理。
        # ------------------------------------------------------------- #
        cross_slot_key_a = f"byai_gateway:redis_compat_test:txn_cross_a:{run_id}"
        cross_slot_key_b = f"byai_gateway:redis_compat_test:txn_cross_b:{run_id}"
        cleanup_keys.extend([cross_slot_key_a, cross_slot_key_b])
        cross_slot_started = time.monotonic()
        try:
            async with redis.pipeline(transaction=True) as pipe:
                pipe.set(cross_slot_key_a, "1")
                pipe.set(cross_slot_key_b, "2")
                await pipe.execute()
            cross_slot_outcome = "succeeded (expected in standalone mode)"
        except CrossSlotTransactionError as e:
            cross_slot_outcome = f"rejected as expected in cluster mode: {e}"
        except Exception as e:  # pylint: disable=broad-exception-caught
            cross_slot_outcome = f"unexpected error: {type(e).__name__}: {e}"
        results.append(
            {
                "name": "MULTI/EXEC cross-slot (unrelated keys, informational)",
                "ok": True,
                "elapsed_ms": round((time.monotonic() - cross_slot_started) * 1000, 2),
                "detail": cross_slot_outcome,
            }
        )
        await context.emit_chunk(
            f"[INFO] MULTI/EXEC cross-slot (unrelated keys): {cross_slot_outcome}\n"
        )

        # ------------------------------------------------------------- #
        # 6. SDK Key 规范：task_group / task_group_results 的 Hash Tag 协同
        #    定位（scatter-gather 记账所依赖）
        # ------------------------------------------------------------- #
        async def _task_group_keys():
            group_id = f"redis-compat-{run_id}"
            group_key = RedisKeys.task_group(group_id)
            results_key = RedisKeys.task_group_results(group_id)
            cleanup_keys.extend([group_key, results_key])
            await redis.hset(group_key, mapping={"total": "1", "completed": "0"})
            await redis.hset(results_key, mapping={"subtask-1": "ok"})
            total = await redis.hget(group_key, "total")
            assert total == "1", total

        await run_check(
            "SDK task_group / task_group_results keys", _task_group_keys()
        )

        # ------------------------------------------------------------- #
        # 7. SDK Key 规范：session_data_stream（emit_chunk 实际落地的 Key）
        # ------------------------------------------------------------- #
        async def _session_data_stream():
            data_stream_key = RedisKeys.session_data_stream(context.session_id)
            length_before = await redis.xlen(data_stream_key)
            await context.emit_chunk("probe chunk for compatibility check\n")
            length_after = await redis.xlen(data_stream_key)
            assert length_after > length_before, (length_before, length_after)

        await run_check("SDK session_data_stream via emit_chunk", _session_data_stream())

        # ------------------------------------------------------------- #
        # 8. SDK Key 规范：Registry 读取（known_workers 全局索引 + 每个
        #    Worker 的 Hash Tag 化子 Key，验证多 Key 扇出在集群下也能工作）
        # ------------------------------------------------------------- #
        async def _registry_fanout():
            workers = await context.get_active_workers()
            return f"{len(workers)} active worker(s)"

        await run_check("SDK registry get_active_workers()", _registry_fanout())

        # ------------------------------------------------------------- #
        # 清理探针 Key，避免在被测 Redis 上留下垃圾数据
        # ------------------------------------------------------------- #
        for key in cleanup_keys:
            try:
                await redis.delete(key)
            except Exception:  # pylint: disable=broad-exception-caught
                pass

        passed = sum(1 for r in results if r["ok"])
        total = len(results)
        summary = f"Redis compatibility check: {passed}/{total} checks passed."
        await context.emit_state(summary)
        await context.emit_chunk(f"\n{summary}\n")

        return {
            "redis_mode": mode,
            "key_schema_version": get_key_schema_version(),
            "passed": passed,
            "total": total,
            "results": results,
        }


# --------------------------------------------------------------------------- #
# Redis 部署形态适配：两种模式的连接信息直接写在代码里，不经过 REDIS_MODE /
# REDIS_CLUSTER_NODES 等环境变量。要切换单机/集群，改下面的 REDIS_DEPLOYMENT
# 常量和对应的连接信息字面量即可，不需要碰 .env / Shell 环境变量。
# --------------------------------------------------------------------------- #
REDIS_DEPLOYMENT: Literal["standalone", "cluster"] = "standalone"

STANDALONE_REDIS = {
    "host": "127.0.0.1",
    "port": 6379,
    "db": 0,
    "username": None,
    "password": None,
}

CLUSTER_REDIS = {
    "nodes": [
        ("127.0.0.1", 6371),
        ("127.0.0.1", 6372),
        ("127.0.0.1", 6373),
        ("127.0.0.1", 6374),
        ("127.0.0.1", 6375),
        ("127.0.0.1", 6376),
    ],
    "username": "default",
    "password": None,
}


if __name__ == "__main__":
    if REDIS_DEPLOYMENT == "cluster":
        # 集群模式要求 v2 Key Schema（Key 带 Cluster Hash Tag），否则跨 Key
        # 命令会触发 CROSSSLOT（见 by_framework.common.redis_client.init_redis）。
        # by-framework SDK 目前没有为这一项开放 run_worker 参数，只能通过
        # REDIS_KEY_SCHEMA_VERSION 环境变量配置（见
        # by_framework.common.constants.get_key_schema_version），所以这是
        # 唯一仍然落在环境变量上的一项，其余 Redis 连接参数都是下面显式传给
        # run_worker 的字面量。
        os.environ["REDIS_KEY_SCHEMA_VERSION"] = "v2"

        run_worker(
            RedisCompatWorker,
            worker_id="redis-compat-worker-1",
            redis_mode="cluster",
            redis_cluster_nodes=CLUSTER_REDIS["nodes"],
            redis_username=CLUSTER_REDIS["username"],
            redis_password=CLUSTER_REDIS["password"],
        )
    else:
        run_worker(
            RedisCompatWorker,
            worker_id="redis-compat-worker-1",
            redis_mode="standalone",
            redis_host=STANDALONE_REDIS["host"],
            redis_port=STANDALONE_REDIS["port"],
            redis_db=STANDALONE_REDIS["db"],
            redis_username=STANDALONE_REDIS["username"],
            redis_password=STANDALONE_REDIS["password"],
        )
