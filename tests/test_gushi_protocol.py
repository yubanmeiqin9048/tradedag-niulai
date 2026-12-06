"""
通过 Gushi 插件公开契约与 `httpx2.MockTransport` 验证协议解析、压缩、超时、分批窗口与错误脱敏。
"""

import gzip
import json
from datetime import datetime, timedelta, timezone
from threading import Event

import httpx2
import pytest
from app.plugin_api import PluginContext, Rejected, Security
from app.plugin_api.sources import SOURCES_CAPABILITY_ID, ObservedMember, SourcesCapability, SourceStrategy

from gushi import Plugin

BJ = timezone(timedelta(hours=8))
START = datetime(2026, 11, 20, 9, 27, tzinfo=BJ)
END = START + timedelta(minutes=3)
STOCK = Security("SZ", "000001")


class FakeClock:
    def __init__(self, at: datetime = START) -> None:
        self.at = at
        self._origin = at

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return (self.at - self._origin).total_seconds()


def make_payload(codes: list[str] | tuple[str, ...] = (), *, strategy: str = "auction_long") -> dict:
    return {
        "ok": True,
        "data": {
            "strategy": {"key": strategy},
            "trading_date": "2026-11-20",
            "is_today": True,
            "stock_count": len(codes),
            "stock_list": [{"stock_code": code, "stock_name": f" 样本{code[-2:]} "} for code in codes],
        },
    }


def open_capability(
    clock: FakeClock,
    handler,
    *,
    token: str = "private-token",
    endpoint: str = "https://www.gushi.in/quant_api/v1/",
) -> tuple[Plugin, SourcesCapability]:
    plugin = Plugin(
        {"endpoint": endpoint, "token": token},
        PluginContext(clock=clock),
        transport=httpx2.MockTransport(handler),
    )
    plugin.start()
    cap = plugin.capability(SOURCES_CAPABILITY_ID)
    assert isinstance(cap, SourcesCapability)
    return plugin, cap


def test_strategies_returns_constant_catalog_without_network_requests() -> None:
    clock = FakeClock(END)
    plugin, cap = open_capability(clock, lambda _: pytest.fail("策略目录不得发起网络请求"))
    try:
        assert cap.strategies() == (
            SourceStrategy("auction_long", "竞价长龙"),
            SourceStrategy("morning_star", "早盘之星"),
            SourceStrategy("auction_alpha", "竞价阿尔法"),
            SourceStrategy("gold_230", "金股230"),
            SourceStrategy("half_past_ten", "十点半"),
        )
    finally:
        plugin.close()


def test_decodes_gzip_validates_and_orders_distinct_candidates() -> None:
    clock = FakeClock(END)

    def send(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.path == "/quant_api/v1/pools"
        assert dict(request.url.params) == {
            "key": "private-token",
            "strategy": "auction_long",
            "date": "2026-11-20",
        }
        assert "gzip" in request.headers.get("accept-encoding", "").lower()
        assert 0 < request.extensions["timeout"]["read"] <= 5
        raw = json.dumps(make_payload(["000001", "688001", "000001"])).encode("utf-8")
        return httpx2.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=httpx2.ByteStream(gzip.compress(raw)),
        )

    plugin, cap = open_capability(clock, send)
    try:
        obs = cap.read("auction_long", START.date(), END + timedelta(minutes=1))
        assert obs.status == "complete"
        assert obs.members == (Security("SH", "688001"), STOCK)
        assert obs.names == {Security("SH", "688001"): "样本01", STOCK: "样本01"}
        assert obs.received_at == END
        assert obs.cutoff is None
        assert obs.replace is True
    finally:
        plugin.close()


def test_404_no_data_returns_pending_and_complete_empty_list_is_distinct() -> None:
    clock = FakeClock(END)
    responses = [
        httpx2.Response(404, json={"ok": False, "error": {"code": "no_data"}}),
        httpx2.Response(200, json=make_payload(())),
    ]
    plugin, cap = open_capability(clock, lambda _: responses.pop(0))
    try:
        deadline = END + timedelta(minutes=1)
        pending = cap.read("auction_long", START.date(), deadline)
        assert pending.status == "pending"
        assert pending.members == ()
        assert pending.received_at == END
        assert pending.next_check_at == END + timedelta(seconds=10)
        assert pending.problem is None
        assert pending.replace is False

        assert pending.next_check_at is not None
        clock.at = pending.next_check_at
        complete = cap.read("auction_long", START.date(), deadline)
        assert complete.status == "complete"
        assert complete.members == ()
        assert complete.received_at == END + timedelta(seconds=10)
        assert complete.replace is True
    finally:
        plugin.close()


@pytest.mark.parametrize("strategy_id", ["auction_long", "auction_alpha"])
def test_batched_window_0927_to_0930_requires_two_distinct_observation_batches(strategy_id: str) -> None:
    clock = FakeClock(START)
    responses = [
        make_payload(["000001"], strategy=strategy_id),
        make_payload(["000001"], strategy=strategy_id),
        make_payload([], strategy=strategy_id),
        make_payload(["000001", "000002"], strategy=strategy_id),
        make_payload([], strategy=strategy_id),
    ]
    calls: list[datetime] = []

    def send(_: httpx2.Request) -> httpx2.Response:
        calls.append(clock.now())
        return httpx2.Response(200, json=responses.pop(0))

    plugin, cap = open_capability(clock, send)
    try:
        day_end = END + timedelta(hours=12)

        clock.at = START - timedelta(seconds=30)
        before = cap.read(strategy_id, START.date(), day_end)
        assert before.status == "pending"
        assert before.received_at is None
        assert before.next_check_at == START
        assert before.cutoff == END
        assert not calls

        clock.at = START
        batch1 = cap.read(strategy_id, START.date(), day_end)
        assert batch1.status == "pending"
        assert batch1.members == (STOCK,)
        assert batch1.cutoff == END
        assert batch1.next_check_at == START + timedelta(seconds=10)
        assert batch1.replace is False

        observed = (ObservedMember(STOCK, START, "样本01"),)
        clock.at = START + timedelta(seconds=10)
        same = cap.read(strategy_id, START.date(), day_end, observed=observed)
        assert same.status == "pending"
        assert same.replace is False

        clock.at = START + timedelta(seconds=20)
        empty_mid = cap.read(strategy_id, START.date(), day_end, observed=observed)
        assert empty_mid.status == "pending"
        assert empty_mid.members == ()
        assert empty_mid.replace is False

        clock.at = START + timedelta(seconds=30)
        batch2 = cap.read(strategy_id, START.date(), day_end, observed=observed)
        assert batch2.status == "complete"
        assert batch2.members == (STOCK, Security("SZ", "000002"))
        assert batch2.cutoff == END
        assert batch2.next_check_at is None
        assert batch2.replace is False

        clock.at = END
        after = cap.read(strategy_id, START.date(), day_end, observed=observed)
        assert after.status == "complete"
        assert after.members == ()
        assert after.cutoff is None
        assert after.replace is True
        assert len(calls) == 5
    finally:
        plugin.close()


def test_non_batched_strategy_completes_immediately_during_morning_window() -> None:
    clock = FakeClock(START)
    plugin, cap = open_capability(
        clock,
        lambda _: httpx2.Response(200, json=make_payload(["000001"], strategy="morning_star")),
    )
    try:
        obs = cap.read("morning_star", START.date(), END + timedelta(minutes=5))
        assert obs.status == "complete"
        assert obs.members == (STOCK,)
        assert obs.cutoff is None
        assert obs.replace is True
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx2.Response(
            200,
            json={**make_payload(), "data": {**make_payload()["data"], "trading_date": "2026-11-19"}},
        ),
        lambda: httpx2.Response(
            200,
            json={
                **make_payload(),
                "data": {
                    **make_payload()["data"],
                    "stock_list": [{"stock_code": "689009", "stock_name": "存托"}],
                    "stock_count": 1,
                },
            },
        ),
        lambda: httpx2.Response(200, json={"ok": False, "data": make_payload()["data"]}),
        lambda: httpx2.Response(200, json={"ok": True, "data": {"trading_date": "2026-11-20"}}),
        lambda: httpx2.Response(
            200,
            json={
                **make_payload(),
                "data": {
                    **make_payload()["data"],
                    "stock_list": [{"stock_code": "000001", "stock_name": 123}],
                },
            },
        ),
        lambda: httpx2.Response(200, content=b"not-json"),
        lambda: httpx2.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=httpx2.ByteStream(b"corrupt-gzip"),
        ),
    ],
)
def test_invalid_payloads_return_failed_with_invalid_problem(response_factory) -> None:
    clock = FakeClock(START)
    plugin, cap = open_capability(clock, lambda _: response_factory())
    try:
        obs = cap.read("auction_long", START.date(), END)
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == "invalid"
        assert obs.next_check_at == START + timedelta(seconds=10)
        assert obs.cutoff == END
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "kind,expected_code",
    [
        ("connect_error", "read_failed"),
        ("read_error", "read_failed"),
        ("read_timeout", "read_failed"),
        ("status_403", "read_failed"),
        ("status_500", "read_failed"),
        ("corrupt_gzip", "invalid"),
        ("bad_json", "invalid"),
    ],
)
def test_errors_are_sanitized_and_never_leak_token(kind: str, expected_code: str, caplog) -> None:
    clock = FakeClock(END)
    secret = "credential-not-for-logs-9f8e7d"

    def send(_: httpx2.Request) -> httpx2.Response:
        if kind == "connect_error":
            raise httpx2.ConnectError(f"failed with {secret}")
        if kind == "read_error":
            raise httpx2.ReadError(f"socket error {secret}")
        if kind == "read_timeout":
            raise httpx2.ReadTimeout(f"timeout {secret}")
        if kind == "status_403":
            return httpx2.Response(403, content=f"denied {secret}".encode())
        if kind == "status_500":
            return httpx2.Response(500, content=f"boom {secret}".encode())
        if kind == "corrupt_gzip":
            return httpx2.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=httpx2.ByteStream(f"corrupt {secret}".encode()),
            )
        return httpx2.Response(200, content=f"not-json {secret}".encode())

    plugin, cap = open_capability(clock, send, token=secret)
    try:
        obs = cap.read("auction_long", START.date(), END + timedelta(minutes=1))
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == expected_code
        assert obs.next_check_at == END + timedelta(seconds=10)
        assert secret not in str(obs.problem) + caplog.text
    finally:
        plugin.close()


def test_timeout_budget_clamps_to_remaining_deadline_and_rejects_expired_before_network() -> None:
    clock = FakeClock(END - timedelta(seconds=1.5))
    timeouts: list[float] = []

    def send(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx2.Response(200, json=make_payload(["000001"]))

    plugin, cap = open_capability(clock, send)
    try:
        obs = cap.read("auction_long", START.date(), END + timedelta(minutes=5))
        assert obs.status == "pending"
        assert timeouts == [pytest.approx(1.5)]

        clock.at = END
        expired = cap.read("auction_long", START.date(), END)
        assert expired.status == "failed"
        assert expired.problem is not None and expired.problem.code == "timeout"
        assert len(timeouts) == 1
    finally:
        plugin.close()


def test_unknown_strategy_missing_token_and_stop_signal_skip_network() -> None:
    clock = FakeClock(END)
    plugin, cap = open_capability(clock, lambda _: pytest.fail("不得发起网络请求"))
    try:
        with pytest.raises(Rejected) as unknown_exc:
            cap.read("unknown_strategy", START.date(), END + timedelta(minutes=1))
        assert unknown_exc.value.problem.code == "invalid"

        stop = Event()
        stop.set()
        stopped = cap.read("auction_long", START.date(), END + timedelta(minutes=1), stop=stop)
        assert stopped.status == "failed"
        assert stopped.problem is not None and stopped.problem.code == "read_failed"
    finally:
        plugin.close()

    empty_plugin, empty_cap = open_capability(clock, lambda _: pytest.fail("无凭据不得联网"), token="")
    try:
        with pytest.raises(Rejected) as missing_exc:
            empty_cap.read("auction_long", START.date(), END + timedelta(minutes=1))
        assert missing_exc.value.problem.code == "read_failed"
    finally:
        empty_plugin.close()
