from __future__ import annotations

import gzip
import json
import zlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlencode

from tradedag_sdk import (
    Clock,
    ConfigField,
    ConfigValue,
    Plugin,
    PluginConfigError,
    PluginContext,
    Problem,
    Rejected,
    Security,
    logger,
    market_for,
)
from tradedag_sdk.sources import (
    ObservedMember,
    SourceObservation,
    SourceReadMode,
    SourcesCapability,
    SourceStrategy,
    StopSignal,
)

_BEIJING = timezone(timedelta(hours=8))
_BATCH_START = time(9, 27)

DEFAULT_ENDPOINT = "https://www.gushi.in/quant_api/v1/"

STRATEGIES: tuple[SourceStrategy, ...] = (
    SourceStrategy("auction_long", "竞价多头策略", point_in_time=True),
    SourceStrategy("morning_star", "晨星量化", point_in_time=True),
    SourceStrategy("auction_alpha", "竞价阿尔法", point_in_time=True),
    SourceStrategy("gold_230", "黄金两点半", point_in_time=True),
    SourceStrategy("half_past_ten", "十点半", point_in_time=True),
)

_STRATEGY_IDS = frozenset(strategy.strategy_id for strategy in STRATEGIES)
BATCHED_STRATEGIES = frozenset({"auction_alpha"})
_RELEASE_TIMES: dict[str, time] = {
    "auction_long": time(9, 25),
    "morning_star": time(9, 25),
    "auction_alpha": time(9, 30),
    "half_past_ten": time(10, 30),
    "gold_230": time(14, 30),
}
POLL_SECONDS = 10
READ_SECONDS = 5
_LIVE_SKEW = timedelta(seconds=READ_SECONDS)


@dataclass(frozen=True)
class _ReadContext:
    as_of_bj: datetime
    release_at: datetime
    publishing: bool
    historical: bool
    cutoff: datetime | None


def _failed_observation(
    context: _ReadContext,
    code: Literal["invalid", "timeout", "read_failed"],
    message: str,
) -> SourceObservation:
    return SourceObservation(
        "failed",
        problem=Problem(code, message),
        next_check_at=context.as_of_bj + timedelta(seconds=POLL_SECONDS),
        cutoff=context.cutoff,
    )


def _empty_observation(context: _ReadContext) -> SourceObservation:
    if context.historical:
        return SourceObservation(
            "complete",
            members=(),
            received_at=context.as_of_bj,
            available_at=context.release_at,
            cutoff=None,
            replace=True,
        )
    return SourceObservation(
        "pending",
        members=(),
        received_at=context.as_of_bj,
        next_check_at=context.as_of_bj + timedelta(seconds=POLL_SECONDS),
        cutoff=context.cutoff,
        replace=False,
    )


class NiulaiSourcesCapability(SourcesCapability):
    """
    Niulai 选股来源能力实现（`tradedag_sdk.sources` v3），无状态执行单次候选观测读取。
    """

    def __init__(self, clock: Clock, *, endpoint: str, token: str, opener: Any) -> None:
        self._clock = clock
        self._endpoint = endpoint.rstrip("/") + "/pools"
        self._token = token
        self._opener = opener

    def strategies(self) -> tuple[SourceStrategy, ...]:
        """
        返回全部声明 `point_in_time=True` 的内置策略目录，调用不发起网络请求。
        """
        return STRATEGIES

    def read(
        self,
        strategy_id: str,
        trading_date: date,
        as_of: datetime,
        deadline: datetime,
        *,
        observed: tuple[ObservedMember, ...] = (),
        mode: SourceReadMode = "live",
        stop: StopSignal | None = None,
    ) -> SourceObservation:
        """
        向选股接口读取一次指定策略、交易日与业务评估时点的候选观测，并按发布规则判断完整性。

        :param trading_date: 目标交易日（按北京时间自然日解释，须与上游响应 `trading_date` 一致）。
        :param as_of: 带时区的业务评估时点（接受任意时区并统一换算为北京时间）；用于策略发布时刻门控、分批窗口截止与下次检查时刻计算，与真实墙钟超时 `deadline` 解耦。
        :param deadline: 本次网络读取允许的最晚真实墙钟时刻（达到或超过即按超时返回 `failed`；实时分批窗口内同时受当日 `09:30` 截止约束）。
        :param observed: 先前已累计观测成员，仅在 `auction_alpha` 真实当日 `09:27–09:30` 实时分批窗口内用于按首次观测时刻统计是否已满两批新证券。
        :param mode: 读取模式；`"live"` 为实时/试运行，`"replay"` 为历史回测或同日回放（不进入实时分批窗口）。
        :param stop: 置位时跳过网络请求并立即返回 `failed` 观测。
        :return: 未达策略当日发布窗口（含历史日期或 `mode="replay"` 下 `auction_alpha` 未满 `09:30`）时返回不联网的 `pending`；到达发布时刻后，在 `trading_date` 严格早于当前真实北京自然日时，`200` 空列表确认为合法空名单 `complete`（`available_at` 为当日发布时刻），`404`（`no_data`）返回 `failed` 表明上游缺少该历史交易日数据；真实当日遇到 `404`（`no_data`）或 `200` 空列表仍返回 `pending` 等待后续轮询；实时分批完成时 `available_at` 为实际完成时刻，其余完整发布为策略当日发布时刻；停止、超时、网络异常或响应不合规均返回脱敏后的 `failed`。
        :raises Rejected: `strategy_id` 不在内置目录或访问凭据为空时抛出。
        """
        if strategy_id not in _STRATEGY_IDS:
            raise Rejected(Problem("invalid", "策略或交易日期无效。"))
        if not self._token:
            raise Rejected(Problem("read_failed", "来源凭据未配置。"))
        wall_now_bj = self._clock.now().astimezone(_BEIJING)
        wall_today = wall_now_bj.date()
        as_of_bj = as_of.astimezone(_BEIJING)
        historical = trading_date < wall_today
        replay = mode == "replay"
        release_at = datetime.combine(trading_date, _RELEASE_TIMES[strategy_id], _BEIJING)
        window_start = datetime.combine(trading_date, _BATCH_START, _BEIJING)
        window_end = datetime.combine(trading_date, _RELEASE_TIMES["auction_alpha"], _BEIJING)
        publishing = (
            not replay
            and trading_date == wall_today
            and strategy_id in BATCHED_STRATEGIES
            and wall_now_bj < window_end
            and as_of_bj < window_end
            and abs(wall_now_bj - as_of_bj) <= _LIVE_SKEW
        )
        context = _ReadContext(
            as_of_bj=as_of_bj,
            release_at=release_at,
            publishing=publishing,
            historical=historical,
            cutoff=window_end if publishing else None,
        )
        effective_deadline = min(deadline, window_end) if publishing else deadline
        if stop is not None and stop.is_set():
            return _failed_observation(context, "read_failed", "选股来源读取已停止。")
        if publishing and as_of_bj < window_start:
            return SourceObservation("pending", next_check_at=window_start, cutoff=context.cutoff)
        if not publishing and as_of_bj < release_at:
            return SourceObservation("pending", next_check_at=release_at)
        remaining = min(float(READ_SECONDS), (effective_deadline - wall_now_bj).total_seconds())
        if remaining <= 0:
            return _failed_observation(context, "timeout", "数据读取已截止。")
        return self._fetch_once(strategy_id, trading_date, context, remaining, observed)

    def _fetch_once(
        self,
        strategy_id: str,
        trading_date: date,
        context: _ReadContext,
        timeout_seconds: float,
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
            logger.exception("niulai.connect_failed", plugin_id="niulai", strategy_id=strategy_id)
            return _failed_observation(context, "read_failed", "来源网络读取失败，等待重试。")
        try:
            if response.status not in (200, 404):
                logger.error(
                    "niulai.http_failed", plugin_id="niulai", strategy_id=strategy_id, http_status=response.status
                )
                return _failed_observation(context, "read_failed", "来源拒绝请求或服务不可用。")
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
                if context.historical:
                    return _failed_observation(context, "read_failed", "上游缺少该历史交易日的选股数据。")
                return _empty_observation(context)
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
            logger.exception("niulai.invalid_response", plugin_id="niulai", strategy_id=strategy_id)
            return _failed_observation(context, "invalid", "候选响应格式、身份或数量不符，等待重试。")
        except OSError, http.client.HTTPException:
            logger.exception("niulai.read_failed", plugin_id="niulai", strategy_id=strategy_id)
            return _failed_observation(context, "read_failed", "来源网络读取失败，等待重试。")
        finally:
            response.close()
        ordered = tuple(securities[key] for key in sorted(securities))
        if not ordered:
            return _empty_observation(context)
        if context.publishing:
            seen = {member.security: member.first_seen_at for member in observed}
            for security in ordered:
                seen.setdefault(security, context.as_of_bj)
            complete = len(set(seen.values())) >= 2
            return SourceObservation(
                "complete" if complete else "pending",
                members=ordered,
                received_at=context.as_of_bj,
                available_at=context.as_of_bj if complete else None,
                next_check_at=None if complete else context.as_of_bj + timedelta(seconds=POLL_SECONDS),
                cutoff=context.cutoff,
                replace=False,
            )
        return SourceObservation(
            "complete",
            members=ordered,
            received_at=context.as_of_bj,
            available_at=context.release_at,
            cutoff=None,
            replace=True,
        )


class NiulaiPlugin(Plugin):
    """
    Niulai 插件容器（框架 v3 / 选股来源能力 v3，对接 Niulai 选股接口）。

    静态元数据由根目录 `pyproject.toml` 声明；构造阶段仅保存配置与上下文，
    不导入标准库网络模块或发起网络连接；`start()` 按需创建 `urllib.request.OpenerDirector`
    与能力对象；`close()` 幂等关闭。
    """

    def __init__(
        self,
        config: dict[str, ConfigValue],
        context: PluginContext,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        opener: Any = None,
    ) -> None:
        super().__init__(config, context)
        self._endpoint = endpoint
        self._injected_opener = opener
        self._opener: Any = None
        self._capability: NiulaiSourcesCapability | None = None

    @classmethod
    def config_fields(cls) -> tuple[ConfigField, ...]:
        """
        声明必填的 `secret` 访问凭据字段；接口地址由插件内置。
        """
        return (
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
        离线校验访问凭据非空、无首尾空白且不含控制字符；失败提示不回显任何配置值。

        :param config: 仅允许包含 `token` 键的配置映射。
        :raises PluginConfigError: 字段集合不匹配或访问凭据格式无效时抛出。
        """
        if config.keys() != {"token"}:
            raise PluginConfigError("请填写有效的访问凭据")
        raw_token = config["token"]
        if not isinstance(raw_token, str) or any(ord(ch) < 32 for ch in raw_token):
            raise PluginConfigError("请填写有效的访问凭据")
        if not raw_token.strip() or raw_token != raw_token.strip():
            raise PluginConfigError("请填写有效的访问凭据")
        return {"token": raw_token}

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
            endpoint=self._endpoint,
            token=str(self.config["token"]),
            opener=opener,
        )

    def capability(self, capability_id: str) -> object | None:
        """
        仅在已启动且请求 `"sources"` 能力时返回选股来源能力实例，其余情况返回 `None`。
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
