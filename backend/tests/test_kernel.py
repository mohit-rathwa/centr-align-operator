import asyncio

import pytest

from app.kernel import Node, RetryableError, demo, execute_graph, validate_graph


def test_invalid_graph():
    with pytest.raises(ValueError, match="cycle"):
        validate_graph([Node("a", ("b",)), Node("b", ("a",))])
    with pytest.raises(ValueError, match="Unknown dependency"):
        validate_graph([Node("a", ("missing",))])
    with pytest.raises(ValueError, match="unique"):
        validate_graph([Node("a"), Node("a")])


def test_parallel_dependency_order():
    async def scenario():
        active = peak = 0
        async def handler(node, inputs, attempt):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return sum(inputs.values()) + 1
        result = await execute_graph([Node("a"), Node("b"), Node("c", ("a", "b"))],
                                     handler, concurrency=2)
        assert peak == 2
        assert result["metrics"]["peak_concurrency"] == 2
        assert result["nodes"][-1]["output"] == 3
        assert result["status"] == "succeeded"
    asyncio.run(scenario())


def test_retry_and_permanent_failure():
    retry = asyncio.run(demo("retry"))
    assert retry["metrics"]["retries"] == 1
    assert retry["nodes"][-1]["output"] == {"verified": True}
    failed = asyncio.run(demo("failure"))
    states = {node["name"]: node["status"] for node in failed["nodes"]}
    assert states == {"ingest": "succeeded", "transform_a": "failed",
                      "transform_b": "succeeded", "aggregate": "blocked", "verify": "blocked"}


def test_retry_budget_and_timeout():
    async def transient(node, inputs, attempt):
        raise RetryableError()
    failed = asyncio.run(execute_graph([Node("a", retries=1)], transient, backoff=0))
    assert failed["nodes"][0]["attempts"] == 2
    assert failed["status"] == "failed"
    async def slow(node, inputs, attempt):
        await asyncio.sleep(1)
    timed_out = asyncio.run(execute_graph([Node("a", retries=3)], slow, timeout=0.01))
    assert timed_out["nodes"][0]["attempts"] == 1
    assert timed_out["status"] == "failed"
