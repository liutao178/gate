from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Optional

import httpx
from pydantic import ValidationError

from app.config import AI_PROVIDER_PRESETS
from app.core.notifier import notifier
from app.core.risk_guard import stop_distance_limits
from app.core.shared_bus import bus
from app.models import SystemSetting
from app.schemas import AgentDecisionSchema


@dataclass
class AgentResult:
    decision: Optional[AgentDecisionSchema]
    ai_source: str
    ai_provider: str
    ai_model: str
    ai_status: str
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: Decimal = Decimal("0")
    error_code: Optional[str] = None
    raw_text: Optional[str] = None


def _failure_code(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or type(exc).__name__ == "APITimeoutError":
        return "AI_TIMEOUT"
    if isinstance(exc, (json.JSONDecodeError, ValidationError, IndexError)):
        return "AI_INVALID_RESPONSE"
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return f"AI_HTTP_{status}"
    if isinstance(exc, httpx.TransportError) or type(exc).__name__ == "APIConnectionError":
        return "AI_CONNECTION"
    return "AI_UNAVAILABLE"


def _mask_decode_key(settings: SystemSetting) -> Optional[str]:
    if settings.openai_api_key_enc:
        return settings.openai_api_key_enc
    return None


SL_MIN = Decimal("1.0")
SL_MAX = Decimal("2.5")


def _stop_constraints(settings: SystemSetting, indicators: dict[str, Any]) -> dict[str, Any]:
    minimum, maximum = stop_distance_limits(settings)
    limits = {
        "min_distance_fraction": float(minimum),
        "max_distance_fraction": float(maximum),
        "adjusted_sl_atr_range": None,
    }
    try:
        entry = Decimal(str(indicators.get("close")))
        atr = Decimal(str(indicators.get("atr")))
    except InvalidOperation:
        return limits
    if not entry.is_finite() or not atr.is_finite() or entry <= 0 or atr <= 0:
        return limits
    lower = max(SL_MIN, minimum * entry / atr)
    upper = min(SL_MAX, maximum * entry / atr)
    if lower <= upper:
        step = Decimal("0.0001")
        lower = lower.quantize(step, rounding=ROUND_CEILING)
        upper = upper.quantize(step, rounding=ROUND_FLOOR)
        if lower <= upper:
            limits["adjusted_sl_atr_range"] = [float(lower), float(upper)]
    return limits


def _clamp_decision(decision: AgentDecisionSchema) -> AgentDecisionSchema:
    sl = min(float(SL_MAX), max(float(SL_MIN), float(decision.adjusted_sl_atr)))
    tp = min(6.0, max(1.5, float(decision.adjusted_tp_atr)))
    return AgentDecisionSchema(
        approve=decision.approve,
        confidence=decision.confidence,
        adjusted_sl_atr=sl,
        adjusted_tp_atr=tp,
        reasoning=decision.reasoning,
    )


class OpenAIAgent:
    def __init__(self) -> None:
        self._fail_streak = 0
        self._circuit_until = 0.0

    def _circuit_active(self) -> bool:
        if time.time() < self._circuit_until:
            bus.ai_circuit_open = True
            return True
        if bus.ai_circuit_open and time.time() >= self._circuit_until:
            bus.ai_circuit_open = False
            self._fail_streak = 0
        return False

    def _trip_circuit(self) -> None:
        self._fail_streak += 1
        if self._fail_streak >= 3:
            self._circuit_until = time.time() + 300
            bus.ai_circuit_open = True
            bus.ai_circuit_until = self._circuit_until

    def _reset_circuit(self) -> None:
        self._fail_streak = 0
        bus.ai_circuit_open = False
        bus.ai_circuit_until = 0.0

    async def judge(
        self,
        settings: SystemSetting,
        *,
        indicators: dict[str, Any],
        positions_overview: list[dict[str, Any]],
        funding: dict[str, Any] | None,
        custom_prompt: str | None,
        allow_mock: bool,
        signal_context: dict[str, Any] | None = None,
    ) -> AgentResult:
        provider = (settings.ai_provider or "openai").lower()
        model = settings.openai_model or AI_PROVIDER_PRESETS.get(provider, {}).get("model", "gpt-4o-mini")
        base_url = settings.openai_base_url or AI_PROVIDER_PRESETS.get(provider, {}).get(
            "base_url", "https://api.openai.com/v1"
        )
        api_key = _mask_decode_key(settings)
        source_label = "DeepSeek" if provider == "deepseek" else "OpenAI"
        timeout_s = max(1.0, int(getattr(settings, "ai_timeout_ms", None) or 8000) / 1000.0)

        if self._circuit_active():
            await notifier.emit(
                event_key="AI_CIRCUIT",
                level="P2",
                title="AI 熔断中",
                message=f"连续失败，熔断至 {self._circuit_until}",
                dedupe_key="ai-circuit",
            )
            return AgentResult(
                decision=None,
                ai_source=source_label,
                ai_provider=provider,
                ai_model=model,
                ai_status="AI_UNAVAILABLE",
                latency_ms=0.0,
                error_code="AI_CIRCUIT",
            )

        if not api_key:
            if allow_mock:
                decision = AgentDecisionSchema(
                    approve=True,
                    confidence=0.55,
                    adjusted_sl_atr=1.5,
                    adjusted_tp_atr=2.5,
                    reasoning="本地模拟研判：无 API Key，仅用于 Dry-Run 演示，非真实模型响应。",
                )
                return AgentResult(
                    decision=_clamp_decision(decision),
                    ai_source="模拟",
                    ai_provider=provider,
                    ai_model=model,
                    ai_status="MOCK",
                    latency_ms=1.0,
                )
            return AgentResult(
                decision=None,
                ai_source=source_label,
                ai_provider=provider,
                ai_model=model,
                ai_status="AI_UNAVAILABLE",
                latency_ms=0.0,
                error_code="AI_NO_KEY",
            )

        # The model used to receive raw indicators only, with no hint of what it was judging. So it
        # read "RSI 78 + price above the upper band" as "overbought, do not chase" and vetoed the
        # trade — while the strategy's own rule is to SHORT exactly there. Worse, ticker-driven bars
        # carry `volume = 0` by design ("unknown"), which the model reported back as corrupt data and
        # treated as a hard veto (10/10 rejections on 2026-12-13, every one citing it).
        system = (
            "你是量化交易风控研判助手。"
            "你会收到一个**方向已由策略决定**的信号（signal 字段：LONG/SHORT）；"
            "你的任务是判断这个信号是否值得放行，而不是判断该做多还是做空——方向、数量、杠杆都不是你的职责。"
            f"只能返回 JSON，字段: approve(bool), confidence(0-1), adjusted_sl_atr({SL_MIN}-{SL_MAX}), "
            "adjusted_tp_atr(1.5-6.0), reasoning(中文)。"
            "止损距离比例为 adjusted_sl_atr × ATR / close。放行时倍数必须在 stop_constraints.adjusted_sl_atr_range 闭区间内，"
            "尽量留出价格取整余量。若区间为 null 或合理止损不在区间内，必须返回 approve=false 并说明原因，不要为放行而缩紧止损。"
            "注意：indicators.volume 为 null 表示当前 bar 的成交量未知（数据源只有 ticker，不携带成交量），"
            "不代表零成交，也不要据此判定数据损坏；量能确实缺失时可以降低 confidence，"
            "但不要把它当成唯一的否决理由。"
        )
        fields = dict(indicators)
        if fields.get("volume") == 0:
            # 0 was still a lie: "no trades" and "we cannot see the volume" are different facts.
            fields["volume"] = None
            fields["volume_note"] = "null = 当前 bar 成交量未知（非零成交）"
        user_payload = {
            "signal": signal_context or {},
            "stop_constraints": _stop_constraints(settings, indicators),
            "indicators": fields,
            "positions": positions_overview,
            "funding": funding,
            "custom_prompt": (custom_prompt or "")[:2000],
        }
        started = time.perf_counter()
        try:
            from openai import AsyncOpenAI

            async with httpx.AsyncClient(trust_env=False, timeout=timeout_s) as transport:
                client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s, http_client=transport)
                resp = await client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                    ],
                    response_format={"type": "json_object"},
                )
            latency = (time.perf_counter() - started) * 1000
            text = resp.choices[0].message.content or "{}"
            data = json.loads(text)
            decision = _clamp_decision(AgentDecisionSchema.model_validate(data))
            usage = getattr(resp, "usage", None)
            pt = int(getattr(usage, "prompt_tokens", 0) or 0)
            ct = int(getattr(usage, "completion_tokens", 0) or 0)
            cost = Decimal(str((pt + ct) * 0.0000002))
            self._reset_circuit()
            return AgentResult(
                decision=decision,
                ai_source=source_label,
                ai_provider=provider,
                ai_model=model,
                ai_status="OK",
                latency_ms=latency,
                prompt_tokens=pt,
                completion_tokens=ct,
                estimated_cost_usd=cost,
                raw_text=text,
            )
        except Exception as exc:  # noqa: BLE001
            latency = (time.perf_counter() - started) * 1000
            self._trip_circuit()
            if self._circuit_active():
                await notifier.emit(
                    event_key="AI_CIRCUIT",
                    level="P2",
                    title="AI 熔断触发",
                    message=f"连续失败/超时，熔断 5 分钟 ({type(exc).__name__})",
                    dedupe_key="ai-circuit-trip",
                )
            if allow_mock and settings.ai_failure_policy == "LOCAL_RULES":
                decision = AgentDecisionSchema(
                    approve=indicators.get("rsi", 50) < 70,
                    confidence=0.4,
                    adjusted_sl_atr=1.5,
                    adjusted_tp_atr=2.5,
                    reasoning=f"本地规则降级：模型调用失败 ({type(exc).__name__})",
                )
                return AgentResult(
                    decision=_clamp_decision(decision),
                    ai_source="本地规则",
                    ai_provider=provider,
                    ai_model=model,
                    ai_status="LOCAL_RULES",
                    latency_ms=latency,
                    error_code="AI_FALLBACK",
                )
            return AgentResult(
                decision=None,
                ai_source=source_label,
                ai_provider=provider,
                ai_model=model,
                ai_status="AI_UNAVAILABLE",
                latency_ms=latency,
                error_code=_failure_code(exc),
            )

    async def test_connectivity(self, settings: SystemSetting) -> dict[str, Any]:
        provider = (settings.ai_provider or "openai").lower()
        model = settings.openai_model
        api_key = _mask_decode_key(settings)
        if not api_key:
            return {
                "ok": False,
                "provider": provider,
                "model": model,
                "latency_ms": 0,
                "error": "API key not configured",
            }
        timeout_s = max(1.0, int(getattr(settings, "ai_timeout_ms", None) or 8000) / 1000.0)
        started = time.perf_counter()
        try:
            from openai import AsyncOpenAI

            async with httpx.AsyncClient(trust_env=False, timeout=timeout_s) as transport:
                client = AsyncOpenAI(
                    api_key=api_key, base_url=settings.openai_base_url, timeout=timeout_s, http_client=transport,
                )
                resp = await client.chat.completions.create(
                    model=model, messages=[{"role": "user", "content": "ping"}], max_tokens=5,
                )
            _ = resp.choices[0].message.content
            return {
                "ok": True,
                "provider": provider,
                "model": model,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "provider": provider,
                "model": model,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": _failure_code(exc),
            }


openai_agent = OpenAIAgent()
