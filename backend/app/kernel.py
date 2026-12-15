"""In-process async DAG scheduler. Tool handlers must be trusted and idempotent if retried."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import Any, Awaitable, Callable


class RetryableError(Exception):
    """Explicitly safe-to-retry transient failure."""


@dataclass(frozen=True)
class Node:
    name: str
    depends_on: tuple[str, ...] = ()
    retries: int = 0


Handler = Callable[[Node, dict[str, Any], int], Awaitable[Any]]


def validate_graph(nodes: list[Node]) -> None:
    names = {n.name for n in nodes}
    if len(names) != len(nodes) or any(not n.name for n in nodes):
        raise ValueError("Node names must be nonempty and unique")
    edges = {n.name: set(n.depends_on) for n in nodes}
    for n in nodes:
        if not 0 <= n.retries <= 3:
            raise ValueError("Retries must be between 0 and 3")
        if not edges[n.name] <= names:
            raise ValueError(f"Unknown dependency for {n.name}")
    resolved: set[str] = set()
    while len(resolved) < len(names):
        ready = {name for name, deps in edges.items() if name not in resolved and deps <= resolved}
        if not ready:
            raise ValueError("Dependency cycle detected")
        resolved.update(ready)


async def execute_graph(
    nodes: list[Node],
    handler: Handler,
    *,
    concurrency: int = 3,
    timeout: float = 5.0,
    backoff: float = 0.05,
) -> dict[str, Any]:
    """Execute ready nodes concurrently; failed prerequisites block their descendants.

    This scheduler does not promise exactly-once side effects or durable execution.
    Only explicit RetryableError is retried; timeouts and other exceptions fail closed.
    """
    validate_graph(nodes)
    if concurrency < 1 or timeout <= 0 or backoff < 0:
        raise ValueError("Invalid execution limits")
    started = monotonic()
    state = {node.name: "pending" for node in nodes}
    attempts = {node.name: 0 for node in nodes}
    outputs: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    active: dict[asyncio.Task, str] = {}
    peak = 0

    def emit(name: str, event: str, **details: Any) -> None:
        trace.append({"node": name, "event": event,
                      "elapsed_ms": round((monotonic() - started) * 1000, 2), **details})

    async def run_node(node: Node) -> None:
        inputs = {dep: outputs[dep] for dep in node.depends_on}
        for attempt in range(1, node.retries + 2):
            attempts[node.name] = attempt
            emit(node.name, "attempt", attempt=attempt)
            try:
                result = await asyncio.wait_for(handler(node, inputs, attempt), timeout)
            except RetryableError:
                if attempt <= node.retries:
                    delay = backoff * 2 ** (attempt - 1)
                    emit(node.name, "retry", attempt=attempt, delay_ms=round(delay * 1000, 2))
                    await asyncio.sleep(delay)
                    continue
                state[node.name] = "failed"
                emit(node.name, "failed", error="retry budget exhausted")
                return
            except Exception as exc:
                state[node.name] = "failed"
                emit(node.name, "failed", error=type(exc).__name__)
                return
            outputs[node.name] = result
            state[node.name] = "succeeded"
            emit(node.name, "succeeded")
            return

    try:
        while any(status == "pending" for status in state.values()) or active:
            # Iterate in declared order to make tie-breaking reproducible.
            for node in nodes:
                if state[node.name] != "pending":
                    continue
                if any(state[dep] in {"failed", "blocked"} for dep in node.depends_on):
                    state[node.name] = "blocked"
                    emit(node.name, "blocked")
                elif len(active) < concurrency and all(state[dep] == "succeeded" for dep in node.depends_on):
                    state[node.name] = "running"
                    emit(node.name, "scheduled")
                    task = asyncio.create_task(run_node(node))
                    active[task] = node.name
                    peak = max(peak, len(active))
            if active:
                done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
                    active.pop(task)
            # With a validated DAG, another pass propagates transitive blocking.
    finally:
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    return {
        "status": "succeeded" if all(s == "succeeded" for s in state.values()) else "failed",
        "nodes": [{"name": n.name, "depends_on": list(n.depends_on), "status": state[n.name],
                   "attempts": attempts[n.name], "output": outputs.get(n.name)} for n in nodes],
        "trace": trace,
        "metrics": {"duration_ms": round((monotonic() - started) * 1000, 2),
                    "peak_concurrency": peak,
                    "retries": sum(max(0, a - 1) for a in attempts.values()),
                    "blocked": sum(s == "blocked" for s in state.values())},
    }


async def demo(scenario: str = "parallel") -> dict[str, Any]:
    """Synthetic ETL workload; no external I/O, credentials, or real mutations."""
    if scenario not in {"serial", "parallel", "retry", "failure"}:
        raise ValueError("Unknown scenario")
    nodes = [
        Node("ingest"),
        Node("transform_a", ("ingest",), retries=1),
        Node("transform_b", ("ingest",)),
        Node("aggregate", ("transform_a", "transform_b")),
        Node("verify", ("aggregate",)),
    ]

    async def handler(node: Node, inputs: dict[str, Any], attempt: int) -> Any:
        await asyncio.sleep(0.08)
        if node.name == "ingest":
            return [2, 3, 5]
        if node.name == "transform_a":
            if scenario == "retry" and attempt == 1:
                raise RetryableError("synthetic transient failure")
            if scenario == "failure":
                raise ValueError("synthetic permanent failure")
            return sum(inputs["ingest"])
        if node.name == "transform_b":
            return len(inputs["ingest"])
        if node.name == "aggregate":
            return {"sum": inputs["transform_a"], "count": inputs["transform_b"]}
        if inputs["aggregate"] != {"sum": 10, "count": 3}:
            raise ValueError("Verification failed")
        return {"verified": True}

    return await execute_graph(nodes, handler, concurrency=1 if scenario == "serial" else 3)
