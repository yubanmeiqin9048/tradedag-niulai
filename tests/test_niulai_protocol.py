import concurrent.futures
import gzip
import http.client
import http.server
import json
import threading
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta, timezone
from threading import Event
from urllib.parse import parse_qs, urlsplit

import pytest
from tradedag_sdk import ConfigValue, PluginContext, Rejected, Security
from tradedag_sdk.sources import (
    SOURCES_CAPABILITY_ID,
    ObservedMember,
    SourceObservation,
    SourcesCapability,
    SourceStrategy,
)

from tradedag_niulai import Plugin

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


class FakeResponse:
    def __init__(
        self,
        status: int,
        *,
        json_body: object | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = http.client.HTTPMessage()
        for key, value in (headers or {}).items():
            self.headers[key] = value
        self._body = json.dumps(json_body).encode("utf-8") if json_body is not None else (content or b"")
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True


class FakeOpener:
    def __init__(self, handler: Callable[[urllib.request.Request, float], FakeResponse]) -> None:
        self._handler = handler
        self.closed = False
        self.close_count = 0

    def open(self, request: urllib.request.Request, timeout: float = 0.0) -> FakeResponse:
        return self._handler(request, timeout)

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


def make_payload(
    codes: list[str] | tuple[str, ...] = (),
    *,
    strategy: str = "auction_long",
    trading_date: str = "2026-11-20",
    is_today: bool = True,
) -> dict:
    return {
        "ok": True,
        "data": {
            "strategy": {"key": strategy},
            "trading_date": trading_date,
            "is_today": is_today,
            "stock_count": len(codes),
            "stock_list": [{"stock_code": code, "stock_name": f" 样本{code[-2:]} "} for code in codes],
        },
    }


def open_capability(
    clock: FakeClock,
    handler: Callable[[urllib.request.Request, float], FakeResponse],
    *,
    token: str = "private-token",
    endpoint: str | None = None,
) -> tuple[Plugin, SourcesCapability]:
    plugin = (
        Plugin({"token": token}, PluginContext(clock=clock), opener=FakeOpener(handler))
        if endpoint is None
        else Plugin({"token": token}, PluginContext(clock=clock), endpoint=endpoint, opener=FakeOpener(handler))
    )
    plugin.start()
    cap = plugin.capability(SOURCES_CAPABILITY_ID)
    assert isinstance(cap, SourcesCapability)
    return plugin, cap


def test_strategies_returns_constant_catalog_without_network_requests() -> None:
    clock = FakeClock(END)
    plugin, cap = open_capability(clock, lambda *_: pytest.fail("策略目录不得发起网络请求"))
    try:
        assert cap.strategies() == (
            SourceStrategy("auction_long", "竞价多头策略", point_in_time=True),
            SourceStrategy("morning_star", "晨星量化", point_in_time=True),
            SourceStrategy("auction_alpha", "竞价阿尔法", point_in_time=True),
            SourceStrategy("gold_230", "黄金两点半", point_in_time=True),
            SourceStrategy("half_past_ten", "十点半", point_in_time=True),
        )
        assert all(strategy.point_in_time is True for strategy in cap.strategies())
    finally:
        plugin.close()


def test_decodes_gzip_validates_and_orders_distinct_candidates() -> None:
    clock = FakeClock(END)
    sent_responses: list[FakeResponse] = []

    def send(request: urllib.request.Request, timeout: float) -> FakeResponse:
        parsed = urlsplit(request.full_url)
        assert request.get_method() == "GET"
        assert parsed.path == "/quant_api/v1/pools"
        assert parse_qs(parsed.query) == {
            "key": ["private-token"],
            "strategy": ["auction_long"],
            "date": ["2026-11-20"],
        }
        assert "gzip" in (request.get_header("Accept-encoding") or "").lower()
        assert 0 < timeout <= 5
        raw = json.dumps(make_payload(["000001", "688001", "000001"])).encode("utf-8")
        response = FakeResponse(200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(raw))
        sent_responses.append(response)
        return response

    plugin, cap = open_capability(clock, send)
    try:
        obs = cap.read("auction_long", START.date(), clock.now(), END + timedelta(minutes=1))
        assert obs.status == "complete"
        assert obs.members == (Security("SH", "688001"), STOCK)
        assert [security.name for security in obs.members] == ["样本01", "样本01"]
        assert obs.received_at == END
        assert obs.cutoff is None
        assert obs.replace is True
        assert len(sent_responses) == 1 and sent_responses[0].closed
    finally:
        plugin.close()


def test_duplicate_rows_keep_latest_nonblank_name_per_security() -> None:
    payload = make_payload(["000001", "000002", "000001", "000001"])
    rows = payload["data"]["stock_list"]
    rows[1]["stock_name"] = " "
    rows[2]["stock_name"] = " 新名称 "
    rows[3]["stock_name"] = ""
    plugin, cap = open_capability(FakeClock(END), lambda *_: FakeResponse(200, json_body=payload))
    try:
        result = cap.read("auction_long", START.date(), END, END + timedelta(minutes=1))
        assert [(security.code, security.name) for security in result.members] == [
            ("000001", "新名称"),
            ("000002", None),
        ]
    finally:
        plugin.close()


def test_accepts_in_scope_etfs_and_mixed_stock_etf_lists_in_single_batch() -> None:
    payload = make_payload(
        ["159915", "510300", "000001", "588000", "158000", "551000", "600000", "510300", "510300", "159915"],
        strategy="auction_long",
    )
    rows = payload["data"]["stock_list"]
    rows[7]["stock_name"] = " 沪深300ETF "
    rows[8]["stock_name"] = "   "
    rows[9]["stock_name"] = " 创业板ETF "
    clock = FakeClock(END)
    plugin, cap = open_capability(clock, lambda *_: FakeResponse(200, json_body=payload))
    try:
        obs = cap.read("auction_long", START.date(), clock.now(), END + timedelta(minutes=1))
        assert obs.status == "complete"
        assert obs.received_at == END
        assert obs.cutoff is None
        assert obs.replace is True
        assert [(security.market, security.code, security.name) for security in obs.members] == [
            ("SH", "510300", "沪深300ETF"),
            ("SH", "551000", "样本00"),
            ("SH", "588000", "样本00"),
            ("SH", "600000", "样本00"),
            ("SZ", "000001", "样本01"),
            ("SZ", "158000", "样本00"),
            ("SZ", "159915", "创业板ETF"),
        ]
    finally:
        plugin.close()


def test_auction_alpha_advances_batched_observation_for_mixed_stock_and_etf_candidates() -> None:
    strategy_id = "auction_alpha"
    clock = FakeClock(START)
    batch1_payload = make_payload(["159915", "510300", "510300"], strategy=strategy_id)
    repeat_payload = make_payload(["510300", "159915"], strategy=strategy_id)
    repeat_payload["data"]["stock_list"][0]["stock_name"] = "沪深300ETF更新"
    batch2_payload = make_payload(
        ["510300", "551000", "588000", "158000", "159915", "000001"],
        strategy=strategy_id,
    )
    responses = [batch1_payload, repeat_payload, batch2_payload]

    plugin, cap = open_capability(clock, lambda *_: FakeResponse(200, json_body=responses.pop(0)))
    try:
        day_end = END + timedelta(hours=12)

        batch1 = cap.read(strategy_id, START.date(), clock.now(), day_end)
        assert batch1.status == "pending"
        assert batch1.members == (Security("SH", "510300"), Security("SZ", "159915"))
        assert batch1.cutoff == END
        assert batch1.next_check_at == START + timedelta(seconds=10)
        assert batch1.replace is False

        observed = tuple(ObservedMember(member, START) for member in batch1.members)
        clock.at = START + timedelta(seconds=10)
        repeated = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert repeated.status == "pending"
        assert [(member.market, member.code, member.name) for member in repeated.members] == [
            ("SH", "510300", "沪深300ETF更新"),
            ("SZ", "159915", "样本15"),
        ]
        assert repeated.next_check_at == START + timedelta(seconds=20)
        assert repeated.replace is False

        clock.at = START + timedelta(seconds=20)
        batch2 = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert batch2.status == "complete"
        assert batch2.members == (
            Security("SH", "510300"),
            Security("SH", "551000"),
            Security("SH", "588000"),
            Security("SZ", "000001"),
            Security("SZ", "158000"),
            Security("SZ", "159915"),
        )
        assert batch2.cutoff == END
        assert batch2.next_check_at is None
        assert batch2.replace is False
        assert batch2.available_at == START + timedelta(seconds=20)
    finally:
        plugin.close()


def test_404_no_data_and_empty_200_return_pending_until_non_empty() -> None:
    clock = FakeClock(END)
    gzipped_no_data = gzip.compress(json.dumps({"ok": False, "error": {"code": "no_data"}}).encode("utf-8"))
    responses = [
        FakeResponse(404, headers={"Content-Encoding": "gzip"}, content=gzipped_no_data),
        FakeResponse(200, json_body=make_payload(())),
        FakeResponse(200, json_body=make_payload(["000001"])),
    ]
    plugin, cap = open_capability(clock, lambda *_: responses.pop(0))
    try:
        deadline = END + timedelta(minutes=1)
        pending_404 = cap.read("auction_long", START.date(), clock.now(), deadline)
        assert pending_404.status == "pending"
        assert pending_404.members == ()
        assert pending_404.received_at == END
        assert pending_404.next_check_at == END + timedelta(seconds=10)
        assert pending_404.problem is None
        assert pending_404.cutoff is None
        assert pending_404.replace is False

        assert pending_404.next_check_at is not None
        clock.at = pending_404.next_check_at
        pending_empty = cap.read("auction_long", START.date(), clock.now(), deadline)
        assert pending_empty.status == "pending"
        assert pending_empty.members == ()
        assert pending_empty.received_at == END + timedelta(seconds=10)
        assert pending_empty.next_check_at == END + timedelta(seconds=20)
        assert pending_empty.problem is None
        assert pending_empty.cutoff is None
        assert pending_empty.replace is False

        assert pending_empty.next_check_at is not None
        clock.at = pending_empty.next_check_at
        complete = cap.read("auction_long", START.date(), clock.now(), deadline)
        assert complete.status == "complete"
        assert complete.members == (STOCK,)
        assert complete.received_at == END + timedelta(seconds=20)
        assert complete.cutoff is None
        assert complete.replace is True
        assert complete.available_at == datetime.combine(START.date(), time(9, 25), BJ)
    finally:
        plugin.close()


def test_auction_alpha_batched_window_0927_to_0930_requires_two_distinct_observation_batches() -> None:
    strategy_id = "auction_alpha"
    clock = FakeClock(START)
    responses = [
        make_payload(["000001"], strategy=strategy_id),
        make_payload(["000001"], strategy=strategy_id),
        make_payload([], strategy=strategy_id),
        make_payload(["000001", "000002"], strategy=strategy_id),
        make_payload([], strategy=strategy_id),
        make_payload(["000001"], strategy=strategy_id),
    ]
    responses[1]["data"]["stock_list"][0]["stock_name"] = "新名称"
    calls: list[datetime] = []

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        calls.append(clock.now())
        return FakeResponse(200, json_body=responses.pop(0))

    plugin, cap = open_capability(clock, send)
    try:
        day_end = END + timedelta(hours=12)

        clock.at = START - timedelta(seconds=30)
        before = cap.read(strategy_id, START.date(), clock.now(), day_end)
        assert before.status == "pending"
        assert before.received_at is None
        assert before.next_check_at == START
        assert before.cutoff == END
        assert not calls

        clock.at = START
        batch1 = cap.read(strategy_id, START.date(), clock.now(), day_end)
        assert batch1.status == "pending"
        assert batch1.members == (STOCK,)
        assert batch1.cutoff == END
        assert batch1.next_check_at == START + timedelta(seconds=10)
        assert batch1.replace is False

        observed = (ObservedMember(batch1.members[0], START),)
        clock.at = START + timedelta(seconds=10)
        same = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert same.status == "pending"
        assert same.members[0].name == "新名称"
        assert same.replace is False

        clock.at = START + timedelta(seconds=20)
        empty_mid = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert empty_mid.status == "pending"
        assert empty_mid.members == ()
        assert empty_mid.cutoff == END
        assert empty_mid.replace is False

        clock.at = START + timedelta(seconds=30)
        batch2 = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert batch2.status == "complete"
        assert batch2.members == (STOCK, Security("SZ", "000002"))
        assert batch2.cutoff == END
        assert batch2.next_check_at is None
        assert batch2.replace is False
        assert batch2.available_at == START + timedelta(seconds=30)

        clock.at = END
        after_empty = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert after_empty.status == "pending"
        assert after_empty.members == ()
        assert after_empty.cutoff is None
        assert after_empty.replace is False

        clock.at = END + timedelta(seconds=10)
        after = cap.read(strategy_id, START.date(), clock.now(), day_end, observed=observed)
        assert after.status == "complete"
        assert after.members == (STOCK,)
        assert after.cutoff is None
        assert after.replace is True
        assert len(calls) == 6
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "strategy_id,release_time",
    [
        ("auction_long", time(9, 25)),
        ("morning_star", time(9, 25)),
        ("half_past_ten", time(10, 30)),
        ("gold_230", time(14, 30)),
    ],
)
def test_non_batched_strategy_waits_for_non_empty_and_completes_in_one_shot(
    strategy_id: str,
    release_time: time,
) -> None:
    release_at = datetime.combine(START.date(), release_time, BJ)
    clock = FakeClock(release_at)
    responses = [
        FakeResponse(200, json_body=make_payload([], strategy=strategy_id)),
        FakeResponse(200, json_body=make_payload(["000001"], strategy=strategy_id)),
    ]
    plugin, cap = open_capability(clock, lambda *_: responses.pop(0))
    try:
        pending = cap.read(strategy_id, START.date(), clock.now(), release_at + timedelta(minutes=5))
        assert pending.status == "pending"
        assert pending.members == ()
        assert pending.next_check_at == release_at + timedelta(seconds=10)
        assert pending.cutoff is None
        assert pending.replace is False

        clock.at = release_at + timedelta(seconds=10)
        obs = cap.read(strategy_id, START.date(), clock.now(), release_at + timedelta(minutes=5))
        assert obs.status == "complete"
        assert obs.members == (STOCK,)
        assert obs.cutoff is None
        assert obs.replace is True
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "strategy_id,release_time",
    [
        ("auction_long", time(9, 25)),
        ("morning_star", time(9, 25)),
        ("half_past_ten", time(10, 30)),
        ("gold_230", time(14, 30)),
    ],
)
@pytest.mark.parametrize("historical", [False, True])
def test_single_shot_strategies_gate_before_release_time_without_network(
    strategy_id: str,
    release_time: time,
    historical: bool,
) -> None:
    trading_day = date(2025, 6, 18) if historical else START.date()
    wall_now = (
        datetime(2026, 11, 20, 15, 30, tzinfo=BJ) if historical else datetime.combine(trading_day, time(9, 0), BJ)
    )
    release_at = datetime.combine(trading_day, release_time, BJ)
    clock = FakeClock(wall_now)
    calls: list[date] = []

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        calls.append(trading_day)
        return FakeResponse(
            200,
            json_body=make_payload(
                ["000001"],
                strategy=strategy_id,
                trading_date=trading_day.isoformat(),
                is_today=not historical,
            ),
        )

    plugin, cap = open_capability(clock, send)
    try:
        before = cap.read(
            strategy_id,
            trading_day,
            release_at - timedelta(seconds=1),
            wall_now + timedelta(seconds=5),
        )
        assert before.status == "pending"
        assert before.members == ()
        assert before.received_at is None
        assert before.next_check_at == release_at
        assert before.cutoff is None
        assert before.replace is False
        assert calls == []

        if not historical:
            clock.at = release_at
            deadline = release_at + timedelta(seconds=5)
        else:
            deadline = wall_now + timedelta(seconds=5)

        at_release = cap.read(strategy_id, trading_day, release_at, deadline)
        assert at_release.status == "complete"
        assert at_release.members == (STOCK,)
        assert at_release.received_at == release_at
        assert at_release.cutoff is None
        assert at_release.replace is True
        assert at_release.available_at == release_at
        assert calls == [trading_day]
    finally:
        plugin.close()


def test_auction_alpha_historical_closed_day_gates_until_0930_and_completes_in_one_shot() -> None:
    trading_day = date(2025, 6, 18)
    wall_now = datetime(2026, 11, 20, 15, 30, tzinfo=BJ)
    release_at = datetime.combine(trading_day, time(9, 30), BJ)
    clock = FakeClock(wall_now)
    calls: list[datetime] = []

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        calls.append(clock.now())
        return FakeResponse(
            200,
            json_body=make_payload(
                ["000001"],
                strategy="auction_alpha",
                trading_date=trading_day.isoformat(),
                is_today=False,
            ),
        )

    plugin, cap = open_capability(clock, send)
    try:
        deadline = wall_now + timedelta(seconds=5)
        for offset in (time(9, 26, 59), time(9, 27, 0), time(9, 28, 30), time(9, 29, 59)):
            as_of = datetime.combine(trading_day, offset, BJ)
            pending = cap.read("auction_alpha", trading_day, as_of, deadline)
            assert pending.status == "pending"
            assert pending.members == ()
            assert pending.received_at is None
            assert pending.next_check_at == release_at
            assert pending.cutoff is None
            assert pending.replace is False
        assert calls == []

        obs = cap.read("auction_alpha", trading_day, release_at, deadline)
        assert obs.status == "complete"
        assert obs.members == (STOCK,)
        assert obs.received_at == release_at
        assert obs.cutoff is None
        assert obs.next_check_at is None
        assert obs.replace is True
        assert len(calls) == 1
    finally:
        plugin.close()


def test_auction_alpha_same_day_replay_after_0930_gates_without_http_leak_and_completes_at_0930() -> None:
    trading_day = START.date()
    wall_now = datetime.combine(trading_day, time(14, 0), BJ)
    release_at = datetime.combine(trading_day, time(9, 30), BJ)
    clock = FakeClock(wall_now)
    calls: list[datetime] = []
    responses = [
        FakeResponse(200, json_body=make_payload(["000001", "000002"], strategy="auction_alpha")),
        FakeResponse(200, json_body=make_payload((), strategy="auction_alpha")),
    ]

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        calls.append(clock.now())
        return responses.pop(0)

    plugin, cap = open_capability(clock, send)
    try:
        deadline = wall_now + timedelta(seconds=5)
        for checkpoint in (time(9, 26, 59), time(9, 27, 0), time(9, 28, 0), time(9, 29, 59)):
            as_of = datetime.combine(trading_day, checkpoint, BJ)
            pending = cap.read("auction_alpha", trading_day, as_of, deadline)
            assert pending == SourceObservation(
                "pending",
                members=(),
                received_at=None,
                next_check_at=release_at,
                cutoff=None,
                problem=None,
                replace=False,
            )
        assert calls == []

        complete = cap.read("auction_alpha", trading_day, release_at, deadline)
        assert complete == SourceObservation(
            "complete",
            members=(STOCK, Security("SZ", "000002")),
            received_at=release_at,
            available_at=release_at,
            next_check_at=None,
            cutoff=None,
            problem=None,
            replace=True,
        )
        assert len(calls) == 1

        empty_today = cap.read("auction_alpha", trading_day, release_at, deadline)
        assert empty_today == SourceObservation(
            "pending",
            members=(),
            received_at=release_at,
            next_check_at=release_at + timedelta(seconds=10),
            cutoff=None,
            problem=None,
            replace=False,
        )
        assert len(calls) == 2
    finally:
        plugin.close()


def test_auction_alpha_intrawindow_lagging_replay_gates_to_0930_while_live_as_of_batches() -> None:
    trading_day = START.date()
    release_at = datetime.combine(trading_day, time(9, 30), BJ)
    clock = FakeClock(datetime.combine(trading_day, time(9, 29), BJ))
    calls: list[tuple[datetime, float]] = []
    responses = [
        FakeResponse(200, json_body=make_payload(["000001"], strategy="auction_alpha")),
        FakeResponse(200, json_body=make_payload(["000001", "000002"], strategy="auction_alpha")),
    ]

    def send(_request: urllib.request.Request, timeout: float) -> FakeResponse:
        calls.append((clock.now(), timeout))
        return responses.pop(0)

    plugin, cap = open_capability(clock, send)
    try:
        for lagging_checkpoint in (time(9, 27, 0), time(9, 28, 0), time(9, 28, 54)):
            lagging_as_of = datetime.combine(trading_day, lagging_checkpoint, BJ)
            gated = cap.read("auction_alpha", trading_day, lagging_as_of, clock.now() + timedelta(minutes=5))
            assert gated == SourceObservation(
                "pending",
                members=(),
                received_at=None,
                next_check_at=release_at,
                cutoff=None,
                problem=None,
                replace=False,
            )
        assert calls == []

        live_first_as_of = clock.now() - timedelta(seconds=1)
        for checkpoint in (live_first_as_of, clock.now()):
            replay = cap.read(
                "auction_alpha", trading_day, checkpoint, clock.now() + timedelta(minutes=5), mode="replay"
            )
            assert replay == SourceObservation("pending", next_check_at=release_at)
        assert calls == []
        batch1 = cap.read("auction_alpha", trading_day, live_first_as_of, clock.now() + timedelta(minutes=5))
        assert batch1.status == "pending"
        assert batch1.members == (STOCK,)
        assert batch1.received_at == live_first_as_of
        assert batch1.next_check_at == live_first_as_of + timedelta(seconds=10)
        assert batch1.cutoff == release_at
        assert batch1.replace is False

        clock.at = datetime.combine(trading_day, time(9, 29, 58), BJ)
        observed = (ObservedMember(STOCK, live_first_as_of),)
        batch2 = cap.read(
            "auction_alpha",
            trading_day,
            clock.now(),
            clock.now() + timedelta(minutes=5),
            observed=observed,
        )
        assert batch2.status == "complete"
        assert batch2.members == (STOCK, Security("SZ", "000002"))
        assert batch2.received_at == clock.now()
        assert batch2.available_at == clock.now()
        assert batch2.next_check_at is None
        assert batch2.cutoff == release_at
        assert batch2.replace is False
        assert len(calls) == 2
        assert calls[1][1] == pytest.approx(2.0)
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "strategy_id,release_time",
    [
        ("auction_long", time(9, 25)),
        ("morning_star", time(9, 25)),
        ("auction_alpha", time(9, 30)),
        ("half_past_ten", time(10, 30)),
        ("gold_230", time(14, 30)),
    ],
)
@pytest.mark.parametrize("kind", ["empty_200", "404_no_data"])
def test_historical_closed_day_empty_200_confirms_empty_and_404_no_data_fails(
    strategy_id: str,
    release_time: time,
    kind: str,
) -> None:
    trading_day = date(2025, 6, 18)
    wall_now = datetime(2026, 11, 20, 15, 30, tzinfo=BJ)
    as_of = datetime.combine(trading_day, release_time, BJ)
    clock = FakeClock(wall_now)

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        if kind == "empty_200":
            return FakeResponse(
                200,
                json_body=make_payload(
                    (),
                    strategy=strategy_id,
                    trading_date=trading_day.isoformat(),
                    is_today=False,
                ),
            )
        body = gzip.compress(json.dumps({"ok": False, "error": {"code": "no_data"}}).encode("utf-8"))
        return FakeResponse(404, headers={"Content-Encoding": "gzip"}, content=body)

    plugin, cap = open_capability(clock, send)
    try:
        obs = cap.read(strategy_id, trading_day, as_of, wall_now + timedelta(seconds=5))
        if kind == "empty_200":
            assert obs == SourceObservation(
                "complete",
                members=(),
                received_at=as_of,
                available_at=as_of,
                next_check_at=None,
                cutoff=None,
                problem=None,
                replace=True,
            )
        else:
            assert obs.status == "failed"
            assert obs.members == ()
            assert obs.problem is not None and obs.problem.code == "read_failed"
            assert obs.next_check_at == as_of + timedelta(seconds=10)
    finally:
        plugin.close()


def test_historical_closed_day_non_no_data_404_still_fails_as_invalid() -> None:
    trading_day = date(2025, 6, 18)
    wall_now = datetime(2026, 11, 20, 15, 30, tzinfo=BJ)
    as_of = datetime.combine(trading_day, time(10, 30), BJ)
    clock = FakeClock(wall_now)
    plugin, cap = open_capability(
        clock,
        lambda *_: FakeResponse(404, json_body={"ok": False, "error": {"code": "other_error"}}),
    )
    try:
        obs = cap.read("half_past_ten", trading_day, as_of, wall_now + timedelta(seconds=5))
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == "invalid"
        assert obs.next_check_at == as_of + timedelta(seconds=10)
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "strategy_id,as_of_time",
    [
        ("auction_alpha", time(9, 35)),
        ("gold_230", time(14, 35)),
    ],
)
def test_live_today_after_release_empty_200_and_404_no_data_stay_pending(
    strategy_id: str,
    as_of_time: time,
) -> None:
    trading_day = START.date()
    as_of = datetime.combine(trading_day, as_of_time, BJ)
    clock = FakeClock(as_of)
    responses = [
        FakeResponse(404, json_body={"ok": False, "error": {"code": "no_data"}}),
        FakeResponse(200, json_body=make_payload((), strategy=strategy_id, trading_date=trading_day.isoformat())),
    ]
    plugin, cap = open_capability(clock, lambda *_: responses.pop(0))
    try:
        deadline = as_of + timedelta(minutes=1)
        obs_404 = cap.read(strategy_id, trading_day, as_of, deadline)
        assert obs_404.status == "pending"
        assert obs_404.members == ()
        assert obs_404.received_at == as_of
        assert obs_404.next_check_at == as_of + timedelta(seconds=10)
        assert obs_404.replace is False

        obs_empty = cap.read(strategy_id, trading_day, as_of, deadline)
        assert obs_empty.status == "pending"
        assert obs_empty.members == ()
        assert obs_empty.received_at == as_of
        assert obs_empty.next_check_at == as_of + timedelta(seconds=10)
        assert obs_empty.replace is False
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: FakeResponse(
            200,
            json_body={**make_payload(), "data": {**make_payload()["data"], "trading_date": "2026-11-19"}},
        ),
        lambda: FakeResponse(
            200,
            json_body={
                **make_payload(),
                "data": {
                    **make_payload()["data"],
                    "stock_list": [{"stock_code": "689009", "stock_name": "存托"}],
                    "stock_count": 1,
                },
            },
        ),
        lambda: FakeResponse(200, json_body={"ok": False, "data": make_payload()["data"]}),
        lambda: FakeResponse(200, json_body={"ok": True, "data": {"trading_date": "2026-11-20"}}),
        lambda: FakeResponse(
            200,
            json_body={
                **make_payload(),
                "data": {
                    **make_payload()["data"],
                    "stock_list": [{"stock_code": "000001", "stock_name": 123}],
                },
            },
        ),
        lambda: FakeResponse(200, content=b"not-json"),
        lambda: FakeResponse(200, headers={"Content-Encoding": "gzip"}, content=b"corrupt-gzip"),
        lambda: FakeResponse(
            200,
            headers={"Content-Encoding": "gzip"},
            content=gzip.compress(json.dumps(make_payload()).encode("utf-8"))[:-4],
        ),
        lambda: FakeResponse(
            200,
            headers={"Content-Encoding": "br"},
            content=json.dumps(make_payload()).encode("utf-8"),
        ),
    ],
)
def test_invalid_payloads_return_failed_with_invalid_problem(
    response_factory: Callable[[], FakeResponse],
) -> None:
    clock = FakeClock(START)
    plugin, cap = open_capability(clock, lambda *_: response_factory())
    try:
        obs = cap.read("auction_alpha", START.date(), clock.now(), END)
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == "invalid"
        assert obs.next_check_at == START + timedelta(seconds=10)
        assert obs.cutoff == END
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "out_of_scope_code",
    [
        "510301",
        "510302",
        "510303",
        "510304",
        "160119",
        "501000",
        "508000",
        "180101",
        "920001",
    ],
)
def test_out_of_scope_and_sh_primary_market_codes_return_sanitized_invalid_failure(
    out_of_scope_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock(START)
    secret = "out-of-scope-secret-token"
    payload = make_payload(["510300", out_of_scope_code], strategy="auction_alpha")
    plugin, cap = open_capability(clock, lambda *_: FakeResponse(200, json_body=payload), token=secret)
    try:
        obs = cap.read("auction_alpha", START.date(), clock.now(), END)
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == "invalid"
        assert obs.next_check_at == START + timedelta(seconds=10)
        assert obs.cutoff == END
        assert secret not in str(obs.problem) + caplog.text
        assert out_of_scope_code not in str(obs.problem)
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "kind,expected_code",
    [
        ("connect_error", "read_failed"),
        ("remote_disconnected", "read_failed"),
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

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        if kind == "connect_error":
            raise ConnectionRefusedError(f"failed with {secret}")
        if kind == "remote_disconnected":
            raise http.client.RemoteDisconnected(f"socket error {secret}")
        if kind == "read_timeout":
            raise TimeoutError(f"timeout {secret}")
        if kind == "status_403":
            return FakeResponse(403, content=f"denied {secret}".encode())
        if kind == "status_500":
            return FakeResponse(500, content=f"boom {secret}".encode())
        if kind == "corrupt_gzip":
            return FakeResponse(
                200,
                headers={"Content-Encoding": "gzip"},
                content=f"corrupt {secret}".encode(),
            )
        return FakeResponse(200, content=f"not-json {secret}".encode())

    plugin, cap = open_capability(clock, send, token=secret)
    try:
        obs = cap.read("auction_long", START.date(), clock.now(), END + timedelta(minutes=1))
        assert obs.status == "failed"
        assert obs.problem is not None and obs.problem.code == expected_code
        assert obs.next_check_at == END + timedelta(seconds=10)
        assert "niulai." in caplog.text and "auction_long" in caplog.text
        assert "https://" not in caplog.text
        assert secret not in str(obs.problem) + caplog.text
    finally:
        plugin.close()


def test_timeout_budget_clamps_to_remaining_deadline_and_rejects_expired_before_network() -> None:
    clock = FakeClock(END - timedelta(seconds=1.5))
    timeouts: list[float] = []

    def send(_request: urllib.request.Request, timeout: float) -> FakeResponse:
        timeouts.append(timeout)
        return FakeResponse(200, json_body=make_payload(["000001"], strategy="auction_alpha"))

    plugin, cap = open_capability(clock, send)
    try:
        obs = cap.read("auction_alpha", START.date(), clock.now(), END + timedelta(minutes=5))
        assert obs.status == "pending"
        assert timeouts == [pytest.approx(1.5)]

        clock.at = END
        expired = cap.read("auction_alpha", START.date(), clock.now(), END)
        assert expired.status == "failed"
        assert expired.problem is not None and expired.problem.code == "timeout"
        assert len(timeouts) == 1
    finally:
        plugin.close()


def test_historical_as_of_decouples_http_timeout_from_wall_clock_deadline() -> None:
    trading_day = date(2024, 3, 15)
    as_of = datetime(2024, 3, 15, 10, 30, tzinfo=BJ)
    wall_now = datetime(2026, 11, 20, 15, 30, tzinfo=BJ)
    clock = FakeClock(wall_now)
    timeouts: list[float] = []

    def send(request: urllib.request.Request, timeout: float) -> FakeResponse:
        timeouts.append(timeout)
        requested_date = parse_qs(urlsplit(request.full_url).query)["date"][0]
        requested_strategy = parse_qs(urlsplit(request.full_url).query)["strategy"][0]
        return FakeResponse(
            200,
            json_body=make_payload(
                ["000001"],
                strategy=requested_strategy,
                trading_date=requested_date,
                is_today=requested_date == wall_now.date().isoformat(),
            ),
        )

    plugin, cap = open_capability(clock, send)
    try:
        obs_short = cap.read("half_past_ten", trading_day, as_of, wall_now + timedelta(seconds=2.5))
        assert obs_short.status == "complete"
        assert obs_short.received_at == as_of
        assert timeouts == [pytest.approx(2.5)]

        obs_clamped = cap.read("half_past_ten", trading_day, as_of, wall_now + timedelta(seconds=30))
        assert obs_clamped.status == "complete"
        assert timeouts[1] == pytest.approx(5.0)

        expired = cap.read("half_past_ten", trading_day, as_of, wall_now)
        assert expired.status == "failed"
        assert expired.problem is not None and expired.problem.code == "timeout"
        assert expired.next_check_at == as_of + timedelta(seconds=10)
        assert len(timeouts) == 2

        replay_before = datetime(2026, 11, 20, 9, 28, tzinfo=BJ)
        replay_gated = cap.read("auction_alpha", wall_now.date(), replay_before, wall_now + timedelta(seconds=3))
        assert replay_gated.status == "pending"
        assert replay_gated.next_check_at == datetime(2026, 11, 20, 9, 30, tzinfo=BJ)
        assert len(timeouts) == 2

        replay_ready = datetime(2026, 11, 20, 9, 30, tzinfo=BJ)
        replay_obs = cap.read("auction_alpha", wall_now.date(), replay_ready, wall_now + timedelta(seconds=3))
        assert replay_obs.status == "complete"
        assert timeouts[2] == pytest.approx(3.0)
    finally:
        plugin.close()


def test_non_beijing_aware_as_of_normalizes_to_beijing_release_boundary() -> None:
    trading_day = date(2025, 6, 18)
    wall_now = datetime(2026, 11, 20, 15, 30, tzinfo=BJ)
    clock = FakeClock(wall_now)
    calls = 0

    def send(_request: urllib.request.Request, _timeout: float) -> FakeResponse:
        nonlocal calls
        calls += 1
        return FakeResponse(
            200,
            json_body=make_payload(
                ["000001"],
                strategy="auction_long",
                trading_date=trading_day.isoformat(),
                is_today=False,
            ),
        )

    plugin, cap = open_capability(clock, send)
    try:
        before_utc = datetime(2025, 6, 18, 1, 24, 59, tzinfo=UTC)
        pending = cap.read("auction_long", trading_day, before_utc, wall_now + timedelta(seconds=5))
        assert pending.status == "pending"
        assert pending.next_check_at == datetime(2025, 6, 18, 9, 25, tzinfo=BJ)
        assert calls == 0

        at_release_utc = datetime(2025, 6, 18, 1, 25, 0, tzinfo=UTC)
        complete = cap.read("auction_long", trading_day, at_release_utc, wall_now + timedelta(seconds=5))
        assert complete.status == "complete"
        assert complete.received_at is not None
        assert complete.received_at == datetime(2025, 6, 18, 9, 25, tzinfo=BJ)
        assert complete.received_at.utcoffset() == timedelta(hours=8)
        assert calls == 1
    finally:
        plugin.close()


def test_unknown_strategy_missing_token_and_stop_signal_skip_network() -> None:
    clock = FakeClock(END)
    plugin, cap = open_capability(clock, lambda *_: pytest.fail("不得发起网络请求"))
    try:
        with pytest.raises(Rejected) as unknown_exc:
            cap.read("unknown_strategy", START.date(), clock.now(), END + timedelta(minutes=1))
        assert unknown_exc.value.problem.code == "invalid"

        stop = Event()
        stop.set()
        stopped = cap.read("auction_long", START.date(), clock.now(), END + timedelta(minutes=1), stop=stop)
        assert stopped.status == "failed"
        assert stopped.problem is not None and stopped.problem.code == "read_failed"
    finally:
        plugin.close()

    empty_plugin, empty_cap = open_capability(clock, lambda *_: pytest.fail("无凭据不得联网"), token="")
    try:
        with pytest.raises(Rejected) as missing_exc:
            empty_cap.read("auction_long", START.date(), clock.now(), END + timedelta(minutes=1))
        assert missing_exc.value.problem.code == "read_failed"
    finally:
        empty_plugin.close()


def test_default_urllib_opener_decodes_gzip_and_handles_404_without_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            strategy = parse_qs(urlsplit(self.path).query).get("strategy", [""])[0]
            assert "gzip" in self.headers.get("Accept-Encoding", "").lower()
            if strategy == "auction_long":
                body = gzip.compress(json.dumps(make_payload(["000001", "688001"])).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if strategy == "morning_star":
                body = gzip.compress(json.dumps({"ok": False, "error": {"code": "no_data"}}).encode("utf-8"))
                self.send_response(404)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(500)
            self.end_headers()

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    clock = FakeClock(END)
    port = server.server_address[1]
    plugin = Plugin(
        {"token": "loopback-secret"},
        PluginContext(clock=clock),
        endpoint=f"http://127.0.0.1:{port}/quant_api/v1/",
    )
    plugin.start()
    cap = plugin.capability(SOURCES_CAPABILITY_ID)
    assert isinstance(cap, SourcesCapability)
    try:
        deadline = END + timedelta(minutes=1)

        ok_obs = cap.read("auction_long", START.date(), clock.now(), deadline)
        assert ok_obs.status == "complete"
        assert ok_obs.members == (Security("SH", "688001"), STOCK)

        pending_obs = cap.read("morning_star", START.date(), clock.now(), deadline)
        assert pending_obs.status == "pending"
        assert pending_obs.members == ()

        clock.at = datetime.combine(START.date(), time(10, 30), BJ)
        server_err = cap.read("half_past_ten", START.date(), clock.now(), clock.now() + timedelta(minutes=1))
        assert server_err.status == "failed"
        assert server_err.problem is not None and server_err.problem.code == "read_failed"
    finally:
        plugin.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_concurrent_and_sequential_instances_isolate_config_batches_stop_and_close() -> None:
    old_requests: list[tuple[str, str]] = []
    new_requests: list[tuple[str, str]] = []
    barrier = threading.Barrier(2)

    def make_handler(
        recorded: list[tuple[str, str]],
        codes: list[str],
        *,
        sync_first: bool = False,
    ) -> Callable[[urllib.request.Request, float], FakeResponse]:
        first_call = True

        def send(request: urllib.request.Request, _timeout: float) -> FakeResponse:
            nonlocal first_call
            if sync_first and first_call:
                first_call = False
                barrier.wait(timeout=5)
            parsed = urlsplit(request.full_url)
            token = parse_qs(parsed.query).get("key", [""])[0]
            recorded.append((f"{parsed.scheme}://{parsed.netloc}{parsed.path}", token))
            return FakeResponse(200, json_body=make_payload(codes, strategy="auction_alpha"))

        return send

    old_opener = FakeOpener(make_handler(old_requests, ["000001"], sync_first=True))
    new_opener = FakeOpener(make_handler(new_requests, ["000002"], sync_first=True))
    old_config: dict[str, ConfigValue] = {"token": "old-token"}
    new_config: dict[str, ConfigValue] = {"token": "new-token"}

    window_clock = FakeClock(START)
    old_plugin = Plugin(
        old_config,
        PluginContext(clock=window_clock),
        endpoint="https://old.example.invalid/v1/",
        opener=old_opener,
    )
    new_plugin = Plugin(
        new_config,
        PluginContext(clock=window_clock),
        endpoint="https://new.example.invalid/v2/",
        opener=new_opener,
    )
    old_config["token"] = "mutated-old"
    new_config["token"] = "mutated-new"

    old_plugin.start()
    new_plugin.start()
    old_cap = old_plugin.capability(SOURCES_CAPABILITY_ID)
    new_cap = new_plugin.capability(SOURCES_CAPABILITY_ID)
    assert isinstance(old_cap, SourcesCapability)
    assert isinstance(new_cap, SourcesCapability)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        old_future = executor.submit(
            old_cap.read, "auction_alpha", START.date(), window_clock.now(), END + timedelta(minutes=5)
        )
        new_future = executor.submit(
            new_cap.read, "auction_alpha", START.date(), window_clock.now(), END + timedelta(minutes=5)
        )
        old_obs: SourceObservation = old_future.result(timeout=5)
        new_obs: SourceObservation = new_future.result(timeout=5)

    assert old_obs.status == "pending"
    assert [(s.market, s.code, s.name) for s in old_obs.members] == [("SZ", "000001", "样本01")]
    assert new_obs.status == "pending"
    assert [(s.market, s.code, s.name) for s in new_obs.members] == [("SZ", "000002", "样本02")]
    assert old_requests == [("https://old.example.invalid/v1/pools", "old-token")]
    assert new_requests == [("https://new.example.invalid/v2/pools", "new-token")]

    stop_signal = Event()
    stop_signal.set()
    stopped = old_cap.read(
        "auction_alpha", START.date(), window_clock.now(), END + timedelta(minutes=5), stop=stop_signal
    )
    assert stopped.status == "failed"
    assert stopped.problem is not None and stopped.problem.code == "read_failed"
    assert len(old_requests) == 1

    old_plugin.close()
    old_plugin.close()
    assert old_opener.close_count == 1
    assert old_plugin.capability(SOURCES_CAPABILITY_ID) is None
    assert new_opener.close_count == 0
    assert new_plugin.capability(SOURCES_CAPABILITY_ID) is new_cap

    window_clock.at = START + timedelta(seconds=10)
    second_new = new_cap.read(
        "auction_alpha",
        START.date(),
        window_clock.now(),
        END + timedelta(minutes=5),
        observed=(ObservedMember(Security("SZ", "000003"), START),),
    )
    assert second_new.status == "complete"
    assert second_new.members == (Security("SZ", "000002", "样本02"),)
    assert second_new.replace is False

    window_clock.at = END
    final_new = new_cap.read("auction_alpha", START.date(), window_clock.now(), END + timedelta(minutes=5))
    assert final_new.status == "complete"
    assert final_new.replace is True
    assert new_requests == [
        ("https://new.example.invalid/v2/pools", "new-token"),
        ("https://new.example.invalid/v2/pools", "new-token"),
        ("https://new.example.invalid/v2/pools", "new-token"),
    ]

    new_plugin.close()
    new_plugin.close()
    assert new_opener.close_count == 1
    assert new_plugin.capability(SOURCES_CAPABILITY_ID) is None
