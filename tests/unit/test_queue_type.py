"""
``queue_type`` decides the ``x-queue-type`` argument of every DURABLE NAMED
queue a service declares: the request queue, ``<Svc>.Events``, and the retry
ladder of each (``.Retry``, ``.DLQ``).

The guarantees under test:
 - unset, every declaration is byte-identical to 2.0.0 (no ``x-queue-type``
   key at all), so an upgrade alone never meets a 406 on an existing queue;
 - set, EVERY durable named queue carries it: a service whose main queue is
   quorum but whose ``.Retry`` is still declared without a type restarts into
   exactly the 406 this option exists to prevent;
 - anonymous queues never carry it: they are exclusive, and a quorum queue
   cannot be exclusive.
"""

import pytest

import protobus
from protobus import (
    CancelListener,
    Config,
    EventListener,
    EventRetryOptions,
    MessageFactory,
    MessageListener,
    MessageService,
    MessageServiceOptions,
    RetryOptions,
)
from protobus.queue_type import InvalidQueueTypeError

from ..helpers import FakeConnection, FakeContext, make_factory

SERVICE_PROTO = """
syntax = "proto3";
package Test;
message Req { string a = 1; }
message Res { string b = 1; }
service Svc { rpc ping(Req) returns (Res); }
"""

DURABLE = [
    "Test.Svc", "Test.Svc.Retry", "Test.Svc.DLQ",
    "Test.Svc.Events", "Test.Svc.Events.Retry", "Test.Svc.Events.DLQ",
]


class Svc(MessageService):
    service_name = "Test.Svc"
    proto_file_name = "unused.proto"

    async def ping(self, request, actor=None):
        return {"b": request.get("a", "") if isinstance(request, dict) else ""}


def args_for(conn: FakeConnection, name: str):
    hits = [q for q in conn.declared_queues if q["queue"] == name]
    return hits[-1]["options"].get("arguments") if hits else None


def context(conn: FakeConnection) -> FakeContext:
    return FakeContext(make_factory(SERVICE_PROTO, "Test.Svc"), conn)


async def start_service(**options) -> FakeConnection:
    """A service with every durable queue protobus can declare: request + event retry on."""
    conn = FakeConnection()
    options.setdefault("event_retry", EventRetryOptions(max_retries=2))
    svc = Svc(context(conn), MessageServiceOptions(**options))
    await svc.init()
    return conn


async def noop(*_a):
    return None


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("PROTOBUS_QUEUE_TYPE", raising=False)


class TestUnsetIsByteIdentical:
    async def test_declares_every_durable_queue_without_an_x_queue_type_key(self):
        conn = await start_service()
        assert args_for(conn, "Test.Svc") == {}
        assert args_for(conn, "Test.Svc.DLQ") == {}
        assert args_for(conn, "Test.Svc.Events") == {}
        assert args_for(conn, "Test.Svc.Events.DLQ") == {}
        assert args_for(conn, "Test.Svc.Retry") == {
            "x-message-ttl": 5000,
            "x-dead-letter-exchange": Config.bus_exchange_name(),
        }
        assert sorted(args_for(conn, "Test.Svc.Events.Retry")) == ["x-dead-letter-exchange", "x-message-ttl"]

    @pytest.mark.parametrize("raw", ["", "  ", "off", "OFF"])
    async def test_treats_an_empty_or_off_env_as_unset(self, monkeypatch, raw):
        monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", raw)
        conn = await start_service()
        for name in DURABLE:
            assert "x-queue-type" not in args_for(conn, name), name


@pytest.mark.parametrize("queue_type", ["quorum", "classic"])
class TestSet:
    async def test_stamps_x_queue_type_on_every_durable_named_queue(self, queue_type):
        conn = await start_service(queue_type=queue_type)
        for name in DURABLE:
            assert (name, args_for(conn, name).get("x-queue-type")) == (name, queue_type)

    async def test_keeps_the_other_arguments_of_each_queue(self, queue_type):
        conn = await start_service(queue_type=queue_type, retry=RetryOptions(3, 5000, 60000))
        assert args_for(conn, "Test.Svc") == {"x-message-ttl": 60000, "x-queue-type": queue_type}
        assert args_for(conn, "Test.Svc.Retry") == {
            "x-message-ttl": 5000,
            "x-dead-letter-exchange": Config.bus_exchange_name(),
            "x-queue-type": queue_type,
        }

    async def test_takes_the_process_wide_default_from_the_env(self, monkeypatch, queue_type):
        monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", queue_type.upper())
        conn = await start_service()
        for name in DURABLE:
            assert (name, args_for(conn, name).get("x-queue-type")) == (name, queue_type)

    async def test_redeclares_the_request_queue_with_the_same_type_after_a_reconnection(self, queue_type):
        conn = FakeConnection()
        listener = MessageListener(conn, True, 1, RetryOptions(0, 5000), None, None, queue_type)
        await listener.init(noop, "Svc")
        await listener._reinitialize()
        declares = [q for q in conn.declared_queues if q["queue"] == "Svc"]
        assert len(declares) == 2
        assert declares[1]["options"]["arguments"] == {"x-queue-type": queue_type}

    async def test_restores_the_whole_ladder_with_the_type_after_a_reconnection(self, queue_type):
        conn = FakeConnection()
        svc = Svc(context(conn), MessageServiceOptions(
            queue_type=queue_type, event_retry=EventRetryOptions(max_retries=2)))
        await svc.init()
        conn.declared_queues.clear()
        await conn.reconnect_now()
        restored = {q["queue"] for q in conn.declared_queues if not q["queue"].startswith("amq.gen")}
        assert restored == set(DURABLE)
        for q in conn.declared_queues:
            if q["queue"] in DURABLE:
                assert q["options"]["arguments"].get("x-queue-type") == queue_type, q["queue"]

    async def test_never_stamps_an_anonymous_exclusive_queue(self, queue_type):
        conn = FakeConnection()
        events = EventListener(conn, MessageFactory(), EventRetryOptions(), queue_type)
        await events.init(None)  # no queue name: anonymous
        cancel = CancelListener(conn)
        await cancel.start()
        anonymous = [q for q in conn.declared_queues if q["queue"].startswith("amq.gen")]
        assert len(anonymous) >= 2
        for q in anonymous:
            assert "x-queue-type" not in (q["options"].get("arguments") or {})


async def test_the_service_option_overrides_the_env_default(monkeypatch):
    monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", "quorum")
    conn = await start_service(queue_type="classic")
    assert args_for(conn, "Test.Svc")["x-queue-type"] == "classic"


class TestRefusalsBeforeAnyBrokerIO:
    def test_refuses_quorum_together_with_max_priority(self):
        conn = FakeConnection()
        with pytest.raises(InvalidQueueTypeError, match=r"quorum.*max_priority|max_priority.*quorum"):
            Svc(context(conn), MessageServiceOptions(queue_type="quorum", max_priority=2))
        assert conn.declared_queues == []

    def test_refuses_quorum_from_the_env_together_with_max_priority(self, monkeypatch):
        monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", "quorum")
        with pytest.raises(InvalidQueueTypeError):
            Svc(context(FakeConnection()), MessageServiceOptions(max_priority=2))

    def test_refuses_quorum_with_max_priority_on_a_bare_listener(self):
        with pytest.raises(InvalidQueueTypeError):
            MessageListener(FakeConnection(), True, 1, None, None, 2, "quorum")

    def test_allows_classic_together_with_max_priority(self):
        svc = Svc(context(FakeConnection()), MessageServiceOptions(queue_type="classic", max_priority=2))
        assert svc.listener._max_priority == 2

    @pytest.mark.parametrize("bad", ["stream", "Quorum", 1, True])
    def test_refuses_an_unknown_queue_type_option(self, bad):
        with pytest.raises(InvalidQueueTypeError):
            Svc(context(FakeConnection()), MessageServiceOptions(queue_type=bad))

    def test_refuses_an_unknown_env_value(self, monkeypatch):
        monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", "quorom")
        with pytest.raises(InvalidQueueTypeError, match="PROTOBUS_QUEUE_TYPE"):
            Svc(context(FakeConnection()), MessageServiceOptions())

    def test_is_a_value_error(self):
        assert issubclass(InvalidQueueTypeError, ValueError)

    def test_exports_the_error_and_helpers_from_the_package_root(self):
        assert protobus.InvalidQueueTypeError is InvalidQueueTypeError
        assert "InvalidQueueTypeError" in protobus.__all__
        assert protobus.validate_queue_type("quorum") == "quorum"


class TestConfig:
    @pytest.mark.parametrize("raw,expected", [
        (None, None), ("", None), ("off", None), (" Quorum ", "quorum"), ("CLASSIC", "classic"),
    ])
    def test_reads_protobus_queue_type(self, monkeypatch, raw, expected):
        if raw is not None:
            monkeypatch.setenv("PROTOBUS_QUEUE_TYPE", raw)
        assert Config.queue_type() == expected
