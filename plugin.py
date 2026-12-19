"""
Niulai 插件与宿主在同一进程运行。容器和选股来源能力 v1 分开实现，导入模块时不连接选股接口。
"""

from __future__ import annotations

import gzip
import json
import zlib
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, ClassVar
from urllib.parse import urlencode, urlsplit

from app.plugin_api import (
    Clock,
    ConfigField,
    ConfigValue,
    Plugin,
    PluginConfigError,
    PluginContext,
    Problem,
    Rejected,
    Security,
    market_for,
)
from app.plugin_api.sources import (
    ObservedMember,
    SourceObservation,
    SourcesCapability,
    SourceStrategy,
    StopSignal,
)

try:
    from app.plugin_api import logger
except ImportError:  # 兼容尚未提供诊断接口的框架 v1 宿主。
    logger = None

_BEIJING = timezone(timedelta(hours=8))

DEFAULT_ENDPOINT = "https://www.gushi.in/quant_api/v1/"

STRATEGIES: tuple[SourceStrategy, ...] = (
    SourceStrategy("auction_long", "竞价多头策略"),
    SourceStrategy("morning_star", "晨星量化"),
    SourceStrategy("auction_alpha", "竞价阿尔法"),
    SourceStrategy("gold_230", "黄金两点半"),
    SourceStrategy("half_past_ten", "十点半"),
)

_STRATEGY_IDS = frozenset(strategy.strategy_id for strategy in STRATEGIES)
BATCHED_STRATEGIES = frozenset({"auction_alpha", "auction_long"})
POLL_SECONDS = 10
READ_SECONDS = 5


class NiulaiSourcesCapability(SourcesCapability):
    """
    Niulai 选股来源能力对象（v1，对接 Niulai 选股接口）；负责策略目录、HTTP 协议校验与 09:27-09:30 分批发布窗口判断，不接触数据库。
    """

    def __init__(self, clock: Clock, *, endpoint: str, token: str, opener: Any) -> None:
        self._clock = clock
        self._endpoint = endpoint.rstrip("/") + "/pools"
        self._token = token
        self._opener = opener

    def strategies(self) -> tuple[SourceStrategy, ...]:
        """
        返回内置策略目录，不发起网络请求。

        :return: 外部策略目录元组。
        """
        return STRATEGIES

    def read(
        self,
        strategy_id: str,
        trading_date: date,
        deadline: datetime,
        *,
        observed: tuple[ObservedMember, ...] = (),
        stop: StopSignal | None = None,
    ) -> SourceObservation:
        """
        向选股接口读取一次指定策略与交易日的候选观测，并按分批发布窗口规则判断完整性。

        :param strategy_id: 外部策略标识。
        :param trading_date: 本次交易日（北京时间自然日）。
        :param deadline: 宿主允许本次读取的最晚截止时刻。
        :param observed: 宿主已累计的先前观测成员，用于 09:27-09:30 分批策略统计来源观测批次。
        :param stop: 可选协作停止信号。
        :return: 明确区分 complete、pending 与 failed 的单次观测结果。
        :raises Rejected: 策略标识未知或凭据未配置时抛出终止拒绝。
        """
        if strategy_id not in _STRATEGY_IDS:
            raise Rejected(Problem("invalid", "策略或交易日期无效。"))
        if not self._token:
            raise Rejected(Problem("read_failed", "来源凭据未配置。"))
        started_at = self._clock.now()
        window_start = datetime.combine(trading_date, time(9, 27), _BEIJING)
        window_end = datetime.combine(trading_date, time(9, 30), _BEIJING)
        publishing = strategy_id in BATCHED_STRATEGIES and started_at < window_end
        cutoff = window_end if publishing else None
        effective_deadline = min(deadline, window_end) if publishing else deadline
        if stop is not None and stop.is_set():
            return SourceObservation(
                "failed",
                problem=Problem("read_failed", "选股来源读取已停止。"),
                next_check_at=started_at + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
            )
        if publishing and started_at < window_start:
            return SourceObservation("pending", next_check_at=window_start, cutoff=cutoff)
        remaining = min(float(READ_SECONDS), (effective_deadline - started_at).total_seconds())
        if remaining <= 0:
            return SourceObservation(
                "failed",
                problem=Problem("timeout", "数据读取已截止。"),
                next_check_at=started_at + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
            )
        return self._fetch_once(strategy_id, trading_date, remaining, publishing, cutoff, observed)

    def _fetch_once(
        self,
        strategy_id: str,
        trading_date: date,
        timeout_seconds: float,
        publishing: bool,
        cutoff: datetime | None,
        observed: tuple[ObservedMember, ...],
    ) -> SourceObservation:
        import http.client
        import urllib.request

        query = urlencode({"key": self._token, "date": trading_date.isoformat(), "strategy": strategy_id})
        request = urllib.request.Request(
            f"{self._endpoint}?{query}",
            headers={"Accept-Encoding": "gzip"},
            method="GET",
        )
        try:
            response = self._opener.open(request, timeout=timeout_seconds)
        except OSError, http.client.HTTPException:
            if logger is not None:
                logger.exception("niulai.connect_failed", plugin_id="niulai", strategy_id=strategy_id)
            return SourceObservation(
                "failed",
                problem=Problem("read_failed", "来源网络读取失败，等待重试。"),
                next_check_at=self._clock.now() + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
            )
        try:
            if response.status not in (200, 404):
                if logger is not None:
                    logger.error(
                        "niulai.http_failed", plugin_id="niulai", strategy_id=strategy_id, http_status=response.status
                    )
                return SourceObservation(
                    "failed",
                    problem=Problem("read_failed", "来源拒绝请求或服务不可用。"),
                    next_check_at=self._clock.now() + timedelta(seconds=POLL_SECONDS),
                    cutoff=cutoff,
                )
            body = response.read()
            encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
            if encoding == "gzip":
                body = gzip.decompress(body)
            elif encoding not in ("", "identity"):
                raise ValueError
            raw = json.loads(body)
            if not isinstance(raw, dict):
                raise TypeError
            if (
                response.status == 404
                and raw.get("ok") is False
                and isinstance(raw.get("error"), dict)
                and raw["error"].get("code") == "no_data"
            ):
                now = self._clock.now()
                return SourceObservation(
                    "pending",
                    members=(),
                    received_at=now,
                    next_check_at=now + timedelta(seconds=POLL_SECONDS),
                    cutoff=cutoff,
                    replace=False,
                )
            if response.status != 200 or raw.get("ok") is not True:
                raise ValueError
            data = raw["data"]
            if not isinstance(data, dict):
                raise TypeError
            rows = data["stock_list"]
            if not isinstance(rows, list) or data["trading_date"] != trading_date.isoformat():
                raise ValueError
            securities: dict[tuple[str, str], Security] = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise TypeError
                code = row["stock_code"]
                name = row["stock_name"]
                if not isinstance(code, str) or not isinstance(name, str):
                    raise TypeError
                if (market := market_for(code)) is None:
                    raise ValueError
                key = (market, code)
                security = Security(market, code, name)
                if security.name or key not in securities:
                    securities[key] = security
        except KeyError, AttributeError, TypeError, ValueError, EOFError, gzip.BadGzipFile, zlib.error:
            if logger is not None:
                logger.exception("niulai.invalid_response", plugin_id="niulai", strategy_id=strategy_id)
            return SourceObservation(
                "failed",
                problem=Problem("invalid", "候选响应格式、身份或数量不符，等待重试。"),
                next_check_at=self._clock.now() + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
            )
        except OSError, http.client.HTTPException:
            if logger is not None:
                logger.exception("niulai.read_failed", plugin_id="niulai", strategy_id=strategy_id)
            return SourceObservation(
                "failed",
                problem=Problem("read_failed", "来源网络读取失败，等待重试。"),
                next_check_at=self._clock.now() + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
            )
        finally:
            response.close()
        now = self._clock.now()
        ordered = tuple(securities[key] for key in sorted(securities))
        if publishing:
            seen = {member.security: member.first_seen_at for member in observed}
            for security in ordered:
                seen.setdefault(security, now)
            complete = len(set(seen.values())) >= 2
            return SourceObservation(
                "complete" if complete else "pending",
                members=ordered,
                received_at=now,
                next_check_at=None if complete else now + timedelta(seconds=POLL_SECONDS),
                cutoff=cutoff,
                replace=False,
            )
        return SourceObservation(
            "complete",
            members=ordered,
            received_at=now,
            cutoff=None,
            replace=True,
        )


class NiulaiPlugin(Plugin):
    """
    Niulai 插件容器（框架 v1 / 选股来源能力 v1，对接 Niulai 选股接口）。

    构造阶段仅保存配置与上下文，不导入标准库网络模块或发起网络连接；
    `start()` 按需创建 `urllib.request.OpenerDirector` 与能力对象；`close()` 幂等关闭。
    """

    plugin_id: ClassVar[str] = "niulai"
    name: ClassVar[str] = "Niulai 选股来源"
    version: ClassVar[str] = "1.0.0"
    framework_version: ClassVar[int] = 1
    capabilities: ClassVar[dict[str, int]] = {"sources": 1}
    dependencies: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        config: dict[str, ConfigValue],
        context: PluginContext,
        *,
        opener: Any = None,
    ) -> None:
        super().__init__(config, context)
        self._injected_opener = opener
        self._opener: Any = None
        self._capability: NiulaiSourcesCapability | None = None

    @classmethod
    def config_fields(cls) -> tuple[ConfigField, ...]:
        """
        声明选股接口地址与访问凭据字段。

        :return: 有序配置字段元组。
        """
        return (
            ConfigField(
                "endpoint",
                "接口地址",
                "text",
                "选股接口根地址，须使用 http 或 https 协议",
                required=True,
                default=DEFAULT_ENDPOINT,
            ),
            ConfigField(
                "token",
                "访问凭据",
                "secret",
                "选股接口访问 token；保存后仅显示已设置状态，不回显内容",
                required=True,
                default=None,
            ),
        )

    @classmethod
    def validate_config(cls, config: dict[str, ConfigValue]) -> dict[str, ConfigValue]:
        """
        校验并归一化接口地址与访问凭据，不发起网络请求，也不回显任何配置值。

        :param config: 已通过宿主基础类型检查的配置字典。
        :return: 归一化后的配置字典。
        :raises PluginConfigError: 接口地址格式无效或访问凭据为空时抛出。
        """
        if config.keys() != {"endpoint", "token"}:
            raise PluginConfigError("请填写有效的接口地址和访问凭据")
        raw_endpoint = config["endpoint"]
        raw_token = config["token"]
        if not isinstance(raw_endpoint, str) or not isinstance(raw_token, str):
            raise PluginConfigError("请填写有效的接口地址和访问凭据")
        if any(ord(ch) < 32 for ch in raw_endpoint) or any(ord(ch) < 32 for ch in raw_token):
            raise PluginConfigError("请填写有效的接口地址和访问凭据")
        endpoint = raw_endpoint.strip()
        parsed = urlsplit(endpoint)
        if (
            not endpoint
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise PluginConfigError("请填写有效的 http 或 https 接口地址")
        if not raw_token.strip() or raw_token != raw_token.strip():
            raise PluginConfigError("请填写有效的访问凭据")
        return {"endpoint": endpoint, "token": raw_token}

    def start(self) -> None:
        """
        按需准备标准库 HTTP opener 并构建选股来源能力对象。
        """
        if self._injected_opener is not None:
            opener = self._injected_opener
        else:
            import urllib.request

            opener = urllib.request.OpenerDirector()
            opener.add_handler(urllib.request.HTTPHandler())
            opener.add_handler(urllib.request.HTTPSHandler())
        self._opener = opener
        self._capability = NiulaiSourcesCapability(
            self.context.clock,
            endpoint=str(self.config["endpoint"]),
            token=str(self.config["token"]),
            opener=opener,
        )

    def capability(self, capability_id: str) -> object | None:
        """
        按能力标识返回选股来源能力对象；未启动或非选股来源能力返回 None。

        :param capability_id: 宿主请求的能力标识。
        :return: `NiulaiSourcesCapability` 实例或 None。
        """
        if capability_id == "sources":
            return self._capability
        return None

    def close(self) -> None:
        """
        幂等关闭底层 HTTP opener 并清除能力对象引用。
        """
        opener = self._opener
        self._opener = None
        self._capability = None
        if opener is not None:
            opener.close()
