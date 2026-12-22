"""
``queue_type`` against a real broker, on a vhost of this test's own whose
default queue type is classic (the RabbitMQ default).

The regression this pins: queues created quorum, services declaring without
``x-queue-type``, and RabbitMQ refusing every restart with 406 "inequivalent
arg 'x-queue-type'". With ``queue_type="quorum"`` the same restart redeclares
cleanly, and RPC, retry and events keep working on quorum queues. Mirrors
test/integration/queue_type.test.ts of the TypeScript port.
"""

import asyncio
import urllib.error
import urllib.parse

import pytest

from protobus import (
    Context,
    EventRetryOptions,
    MessageService,
    MessageServiceOptions,
    RetryOptions,
    ServiceProxy,
)

from . import mgmt
from .conftest import unique

PROTO = """
syntax = "proto3";
package QT;
message Req { string action = 1; }
message Res { string result = 1; }
message Ping { string note = 1; }
service Svc { rpc run(QT.Req) returns (QT.Res); }
"""

DURABLE = ["QT.Svc", "QT.Svc.Retry", "QT.Svc.DLQ", "QT.Svc.Events", "QT.Svc.Events.Retry", "QT.Svc.Events.DLQ"]


class Svc(MessageService):
    service_name = "QT.Svc"
    proto_file_name = ""
    Proto = PROTO

    def __init__(self, context, queue_type=None):
        super().__init__(context, MessageServiceOptions(
            queue_type=queue_type,
            retry=RetryOptions(max_retries=3, retry_delay_ms=200),
            event_retry=EventRetryOptions(max_retries=2, retry_delay_ms=200),
        ))
        self.failures_left = 0
        self.event_failures_left = 0
        self.events = []

    async def run(self, request, *_a):
        if request.get("action") == "flaky" and self.failures_left > 0:
            self.failures_left -= 1
            raise RuntimeError("transient")
        return {"result": f"ok:{request.get('action')}"}


@pytest.fixture
async def vhost(amqp_url, monkeypatch):
    monkeypatch.delenv("PROTOBUS_QUEUE_TYPE", raising=False)
    if not await mgmt.run_blocking(mgmt.management_available):
        pytest.skip(f"RabbitMQ management API not reachable at {mgmt.ORIGIN}")
    name = unique("protobus-queue-type-")
    url = await mgmt.create_vhost(name, amqp_url)
    started = []

    async def start(queue_type=None):
        context = Context()
        await context.init(url, [])
        started.append(context)
        svc = Svc(context, queue_type)
        try:
            await svc.init()
        except BaseException:
            await context.close()
            started.remove(context)
            raise

        async def on_ping(event, *_a):
            if svc.event_failures_left > 0:
                svc.event_failures_left -= 1
                raise RuntimeError("event transient")
            svc.events.append(event["note"])

        await svc.subscribe_event("QT.Ping", on_ping)
        return context, svc

    async def stop(context, svc):
        await svc.close()
        await context.close()
        started.remove(context)

    def queue(queue_name):
        path = f"/api/queues/{urllib.parse.quote(name, safe='')}/{urllib.parse.quote(queue_name, safe='')}"
        try:
            return mgmt.api(path)
        except urllib.error.HTTPError:
            return None

    yield start, stop, queue
    for context in list(started):
        try:
            await context.close()
        except Exception:
            pass
    await mgmt.delete_vhost(name)


async def wait_for(check, seconds=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not check():
        if loop.time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.05)


async def test_quorum_every_durable_queue_is_quorum_and_rpc_retry_events_work(vhost):
    start, stop, queue = vhost
    context, svc = await start("quorum")
    for name in DURABLE:
        q = await mgmt.run_blocking(queue, name)
        assert (name, q and q["type"]) == (name, "quorum")
        assert q["arguments"]["x-queue-type"] == "quorum"

    client = ServiceProxy(context, "QT.Svc")
    await client.init()
    assert await client.run({"action": "plain"}) == {"result": "ok:plain"}

    # Two failures climb the .Retry ladder (TTL + dead-letter on a quorum queue) and succeed.
    svc.failures_left = 2
    assert await client.run({"action": "flaky"}) == {"result": "ok:flaky"}
    assert svc.failures_left == 0

    svc.event_failures_left = 1
    await context.publish_event("QT.Ping", {"note": "hello"}, "EVENT.QT.Ping")
    await wait_for(lambda: "hello" in svc.events)
    assert svc.event_failures_left == 0

    # A restart redeclares every queue without a 406.
    await stop(context, svc)
    context, svc = await start("quorum")
    assert (await mgmt.run_blocking(queue, "QT.Svc"))["type"] == "quorum"
    await stop(context, svc)


async def test_reproduces_the_406_without_queue_type_and_quorum_fixes_it(vhost):
    start, stop, _queue = vhost
    await stop(*await start("quorum"))
    # The vhost default is classic: a declare without x-queue-type is refused.
    with pytest.raises(Exception, match=r"inequivalent arg 'x-queue-type'"):
        await start(None)
    await stop(*await start("quorum"))


async def test_unset_queues_are_the_vhost_default_with_the_pre_2_1_arguments(vhost):
    start, stop, queue = vhost
    context, svc = await start(None)
    main = await mgmt.run_blocking(queue, "QT.Svc")
    assert main["type"] == "classic"
    # RabbitMQ 4.x records the vhost default it applied as x-queue-type on the
    # queue; everything else must be what 2.0.0 sent (nothing). What the client
    # SENDS is pinned byte for byte in tests/unit/test_queue_type.py.
    sent = {k: v for k, v in main["arguments"].items() if k != "x-queue-type"}
    assert sent == {}
    dlq = await mgmt.run_blocking(queue, "QT.Svc.DLQ")
    assert {k: v for k, v in dlq["arguments"].items() if k != "x-queue-type"} == {}
    await stop(context, svc)
