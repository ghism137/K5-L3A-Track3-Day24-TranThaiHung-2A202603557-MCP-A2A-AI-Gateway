"""L3A multi-agent workflow: coordinator + specialist agents + verifier, AI có kiểm soát.

Luồng một case:
  1. intake-agent  : đọc lời khách bằng LLM (qua LLMGateway) + bộ luật regex chạy song song.
                     LLM chỉ được PHÂN LOẠI lời khai; không bao giờ quyết định tiền hay trách nhiệm.
  2. order-agent   : get_order, get_order_items
  3. payment-agent : get_payments          (luôn chạy khi đơn tồn tại)
     refund-agent  : get_refunds           (khi đơn canceled/unavailable hoặc khách hỏi hoàn tiền)
     shipment-agent: get_shipment          (khi đơn đã giao hoặc khách kêu trễ/không nhận)
  4. coordinator   : chọn primary_issue từ evidence (luật xác định), lời khai chỉ dùng để ưu tiên
  5. policy-agent  : get_policy(topic) -> áp luật tiền hoàn / trách nhiệm
  6. verifier      : kiểm invariant; trượt thì HẠ CẤP (needs_investigation), không "sửa cho đẹp"

Mọi evidence lấy qua ``gateway.try_call`` (không raise): một nguồn lỗi chỉ làm hạ cấp kết luận,
không mất evidence đã có. Mọi ``evidence_ref`` trong output đều là ref server đã cấp trong case này.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .llm_gateway import LLMGateway, json_object_validator
from .llm_provider import build_llm_gateway
from .resilience import ResilientGateway
from .trace import TraceWriter

# ---------------------------------------------------------------------------
# Hằng số
# ---------------------------------------------------------------------------

# Loại lời khai (claim) mà intake-agent được phép trả về. Ngoài tập này = câu trả lời hỏng.
CLAIM_CATEGORIES = (
    "LATE_DELIVERY", "NOT_RECEIVED", "MULTIPLE_CHARGES", "OVERCHARGE",
    "CANCELED_CHARGED", "REFUND_NOT_RECEIVED", "UNAVAILABLE_CHARGED", "GENERAL_INQUIRY",
)

# Lời khai nào "khớp" với primary_issue nào. Dùng để ưu tiên khi evidence có nhiều phát hiện.
CLAIM_FAMILY: dict[str, set[str]] = {
    "LATE_DELIVERY": {"late_delivery_seller", "late_delivery_logistics"},
    "NOT_RECEIVED": {"late_delivery_seller", "late_delivery_logistics"},
    "MULTIPLE_CHARGES": {"duplicate_charge", "payment_mismatch", "valid_split_payment"},
    "OVERCHARGE": {"payment_mismatch", "duplicate_charge"},
    "CANCELED_CHARGED": {"canceled_order_paid", "refund_pending", "refund_failed"},
    "REFUND_NOT_RECEIVED": {"refund_pending", "refund_failed", "canceled_order_paid"},
    "UNAVAILABLE_CHARGED": {"unavailable_order_paid"},
    "GENERAL_INQUIRY": set(),
}

# Nhóm lời khai mà khi evidence nói ngược lại thì kết luận unsupported_claim.
DELIVERY_CLAIMS = {"LATE_DELIVERY", "NOT_RECEIVED"}
CHARGE_CLAIMS = {"MULTIPLE_CHARGES", "OVERCHARGE"}

# Topic policy cho từng loại vấn đề.
POLICY_TOPIC = {
    "canceled_order_paid": "refund",
    "unavailable_order_paid": "refund",
    "duplicate_charge": "payments",
    "payment_mismatch": "payments",
    "valid_split_payment": "payments",
    "late_delivery_seller": "late_delivery",
    "late_delivery_logistics": "late_delivery",
    "refund_pending": "refund_sla",
    "refund_failed": "refund_sla",
}

# Khoá phải có trong nội dung policy thì luật mới được coi là áp dụng được.
POLICY_REQUIRED_KEYS = {
    "canceled_order_paid": ("canceled_or_unavailable_after_payment", "refund_line_entity"),
    "unavailable_order_paid": ("canceled_or_unavailable_after_payment", "refund_line_entity"),
    "duplicate_charge": ("duplicate_capture",),
    "payment_mismatch": ("overcharge",),
    "valid_split_payment": ("split_payment",),
    "late_delivery_seller": ("definition", "compensation", "responsibility"),
    "late_delivery_logistics": ("definition", "compensation", "responsibility"),
    "refund_pending": ("processing_days", "pending_within_sla"),
    "refund_failed": ("failed_refund",),
}

# Evidence (domain) cần trích dẫn cho từng kết luận (GUIDE mục 2).
REQUIRED_DOMAINS = {
    "canceled_order_paid": ("order", "payment"),
    "unavailable_order_paid": ("order", "item", "payment"),
    "duplicate_charge": ("payment", "item"),
    "payment_mismatch": ("payment", "item"),
    "valid_split_payment": ("payment", "item"),
    "late_delivery_seller": ("order", "item", "shipment"),
    "late_delivery_logistics": ("order", "item", "shipment"),
    "refund_pending": ("order", "refund"),
    "refund_failed": ("order", "refund"),
}

DOMAIN_TOOL = {"order": "get_order", "item": "get_order_items", "payment": "get_payments",
               "shipment": "get_shipment", "refund": "get_refunds"}

MONEY_EPS = 0.01
LLM_SYSTEM_PROMPT = (
    "You classify ONE e-commerce customer complaint. The customer may be wrong; you do not "
    "decide facts, money or responsibility. Return ONLY a JSON object with keys:\n"
    '  "claim_category": one of ' + ", ".join(CLAIM_CATEGORIES) + ",\n"
    '  "claimed_amount_brl": number or null (amount the customer states, if any),\n'
    '  "claimed_days_late": integer or null ("more than a week" = 7),\n'
    '  "order_ids": list of 32-character hex order ids written in the text.\n'
    "Categories: LATE_DELIVERY=arrived late; NOT_RECEIVED=never got the package; "
    "MULTIPLE_CHARGES=charged twice/several charges; OVERCHARGE=charged more than the price; "
    "CANCELED_CHARGED=order canceled but money taken; REFUND_NOT_RECEIVED=asks where the refund "
    "is; UNAVAILABLE_CHARGED=item unavailable/out of stock but paid; GENERAL_INQUIRY=anything "
    "else (vague question, no specific claim)."
)

# ---------------------------------------------------------------------------
# Cấu trúc dữ liệu
# ---------------------------------------------------------------------------


@dataclass
class Claim:
    """Lời khai của khách sau khi intake-agent đọc. Chỉ là giả thuyết, không phải sự thật."""

    category: str
    claimed_amount: float | None
    claimed_days_late: int | None
    source: str  # "openai:<model>" | "rule_fallback" | "rules_only"
    rule_category: str
    agree_with_rules: bool
    rejected_order_ids: int  # số order_id LLM đưa ra mà không nằm trong referenced_order_ids


@dataclass
class CaseContext:
    """Trạng thái của một case: evidence đã nhận, ref hợp lệ, lỗi nguồn."""

    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    received_refs: set[str] = field(default_factory=set)
    failures: list[str] = field(default_factory=list)

    @property
    def cid(self) -> str:
        return self.case["case_id"]

    def data(self, key: str) -> dict[str, Any] | None:
        ev = self.evidence.get(key)
        return ev["data"] if ev else None

    def ref(self, key: str) -> str | None:
        ev = self.evidence.get(key)
        return ev["evidence_ref"] if ev else None


@dataclass
class Decision:
    """Kết luận nghiệp vụ trước khi verifier kiểm."""

    issue: str
    status: str
    confidence: float
    cause_code: str
    parties: list[dict[str, Any]]
    refund_lines: list[dict[str, Any]]
    actions: list[str]
    cite_keys: list[str]
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    claim_verdict: str = "supported"


# ---------------------------------------------------------------------------
# Tiện ích trace + gọi tool
# ---------------------------------------------------------------------------


def _assign(ctx: CaseContext, agent: str, code: str) -> None:
    ctx.trace.emit(case_id=ctx.cid, event_type="task_assigned", actor="coordinator",
                   target=agent, decision_code=code)


def _handoff(ctx: CaseContext, agent: str, code: str,
             attributes: dict[str, Any] | None = None) -> None:
    ctx.trace.emit(case_id=ctx.cid, event_type="handoff", actor=agent, target="coordinator",
                   decision_code=code[:80], attributes=attributes)


async def _fetch(ctx: CaseContext, agent: str, tool: str, key: str | None = None,
                 **arguments: str) -> dict[str, Any] | None:
    """Gọi tool qua ResilientGateway.try_call; chỉ evidence thật mới được lưu và ghi trace."""
    outcome = await ctx.gateway.try_call(tool, case_id=ctx.cid, **arguments)
    if not outcome.ok or outcome.evidence is None:
        ctx.failures.append(f"{tool}:{outcome.error_kind}")
        return None
    evidence = outcome.evidence
    ctx.evidence[key or tool] = evidence
    ctx.received_refs.add(evidence["evidence_ref"])
    ctx.trace.emit(case_id=ctx.cid, event_type="tool_result_consumed", actor=agent,
                   tool_name=tool, evidence_refs=[evidence["evidence_ref"]])
    return evidence


def _day(value: str | None) -> str | None:
    """Ngày lịch 'YYYY-MM-DD' (GUIDE: trễ tính theo ngày lịch, không theo giờ)."""
    return value[:10] if value else None


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


def _money(value: float) -> float:
    return round(value + 1e-9, 2)


def _found(data: dict[str, Any] | None) -> bool:
    # Server chỉ ghi found=false khi không có entity; evidence có dữ liệu thì coi là found.
    return bool(data) and data.get("found", True) is not False


# ---------------------------------------------------------------------------
# 1. Intake agent: LLM có kiểm soát + luật regex
# ---------------------------------------------------------------------------

_LLM: LLMGateway | None = None


def _llm() -> LLMGateway:
    """Một LLMGateway cho cả lần chạy (cache, circuit breaker và thống kê dùng chung)."""
    global _LLM
    if _LLM is None:
        _LLM = build_llm_gateway()
    return _LLM


_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("REFUND_NOT_RECEIVED", re.compile(
        r"(haven't|have not|not|never) (yet )?received (my |the )?refund"
        r"|where is the refund", re.I)),
    ("UNAVAILABLE_CHARGED", re.compile(r"unavailable|out of stock", re.I)),
    ("CANCELED_CHARGED", re.compile(r"cancel+ed.*(charged|money|paid)", re.I)),
    ("MULTIPLE_CHARGES", re.compile(
        r"twice|double charge|more than one charge|same charge|several payments", re.I)),
    ("OVERCHARGE", re.compile(r"charged more|more than the price|does not match", re.I)),
    ("NOT_RECEIVED", re.compile(r"never received|not received|didn't receive", re.I)),
    ("LATE_DELIVERY", re.compile(r"\blate\b|after the promised", re.I)),
)


def _rule_claim(message: str) -> dict[str, Any]:
    """Bộ luật xác định: vừa là fallback khi LLM lỗi, vừa là phép đối chiếu khi LLM chạy được."""
    category = next((name for name, rx in _RULES if rx.search(message)), "GENERAL_INQUIRY")
    amount = re.search(r"R\$\s?(\d+(?:[.,]\d{1,2})?)", message)
    days = re.search(r"(\d+)\s+days?\s+late", message, re.I)
    return {
        "claim_category": category,
        "claimed_amount_brl": float(amount.group(1).replace(",", ".")) if amount else None,
        "claimed_days_late": int(days.group(1)) if days else (
            7 if re.search(r"more than a week", message, re.I) else None),
        "order_ids": re.findall(r"\b[0-9a-f]{32}\b", message),
    }


def _validate_llm_claim(text: str) -> dict[str, Any]:
    """Kiểm soát đầu ra LLM: đúng JSON, đúng enum, đúng kiểu. Sai -> ValueError -> failover."""
    value = json_object_validator("claim_category", "order_ids")(text)
    if value["claim_category"] not in CLAIM_CATEGORIES:
        raise ValueError(f"claim_category outside enum: {value['claim_category']!r}")
    if not isinstance(value["order_ids"], list):
        raise ValueError("order_ids is not a list")
    amount = value.get("claimed_amount_brl")
    if amount is not None and not isinstance(amount, int | float):
        raise ValueError("claimed_amount_brl is not a number")
    days = value.get("claimed_days_late")
    if days is not None and not isinstance(days, int):
        raise ValueError("claimed_days_late is not an integer")
    return value


async def _intake_agent(ctx: CaseContext) -> Claim:
    message = ctx.case.get("customer_message", "")
    rules = _rule_claim(message)
    gateway = _llm()
    if gateway.providers:
        result = await gateway.complete(
            system=LLM_SYSTEM_PROMPT, prompt=message,
            fallback=lambda: rules, validate=_validate_llm_claim,
            idempotency_key=f"intake:{ctx.cid}",
        )
        parsed, source = result.parsed, result.provider
    else:
        parsed, source = rules, "rules_only"
    allowed = set(ctx.case.get("referenced_order_ids", []))
    rejected = len([oid for oid in parsed.get("order_ids", []) if oid not in allowed])
    claim = Claim(
        category=parsed["claim_category"],
        claimed_amount=parsed.get("claimed_amount_brl"),
        claimed_days_late=parsed.get("claimed_days_late"),
        source=source,
        rule_category=rules["claim_category"],
        agree_with_rules=parsed["claim_category"] == rules["claim_category"],
        rejected_order_ids=rejected,
    )
    # Chỉ ghi nhãn và cờ kiểm soát vào trace, không ghi prompt hay câu trả lời của LLM.
    _handoff(ctx, "intake-agent", f"CLAIM_{claim.category}", {
        "claim_source": claim.source,
        "rule_category": claim.rule_category,
        "llm_rule_agree": claim.agree_with_rules,
        "llm_order_ids_rejected": claim.rejected_order_ids,
    })
    return claim


# ---------------------------------------------------------------------------
# 2-3. Specialist agents (mỗi agent chỉ gọi tool trong miền của mình)
# ---------------------------------------------------------------------------


async def _order_agent(ctx: CaseContext, order_id: str) -> str:
    _assign(ctx, "order-agent", "LOOKUP_ORDER")
    order = await _fetch(ctx, "order-agent", "get_order", order_id=order_id)
    if order is None:
        _handoff(ctx, "order-agent", "ORDER_LOOKUP_FAILED")
        return "failed"
    if not _found(order["data"]):
        _handoff(ctx, "order-agent", "ORDER_NOT_FOUND")
        return "not_found"
    await _fetch(ctx, "order-agent", "get_order_items", order_id=order_id)
    _handoff(ctx, "order-agent", f"ORDER_{str(order['data'].get('order_status')).upper()}")
    return "found"


async def _payment_agent(ctx: CaseContext, order_id: str) -> None:
    _assign(ctx, "payment-agent", "CHECK_PAYMENTS")
    ev = await _fetch(ctx, "payment-agent", "get_payments", order_id=order_id)
    if ev is None:
        _handoff(ctx, "payment-agent", "PAYMENTS_LOOKUP_FAILED")
        return
    facts = _payment_facts(ctx)
    code = ("PAYMENTS_DUPLICATE_CAPTURE" if facts["duplicates"] else
            "PAYMENTS_ABOVE_ORDER_TOTAL" if facts["overcharge"] > MONEY_EPS else
            "PAYMENTS_SPLIT_MATCH_TOTAL" if facts["split_ok"] else "PAYMENTS_CONSISTENT")
    _handoff(ctx, "payment-agent", code, {"captures": len(facts["captured"])})


async def _refund_agent(ctx: CaseContext, order_id: str) -> None:
    _assign(ctx, "refund-agent", "CHECK_REFUNDS")
    ev = await _fetch(ctx, "refund-agent", "get_refunds", order_id=order_id)
    if ev is None:
        _handoff(ctx, "refund-agent", "REFUNDS_LOOKUP_FAILED")
        return
    statuses = sorted({r.get("status", "unknown") for r in ev["data"].get("refunds", [])})
    _handoff(ctx, "refund-agent", "REFUND_" + ("_".join(statuses).upper() or "NONE"))


async def _shipment_agent(ctx: CaseContext, order_id: str) -> None:
    _assign(ctx, "shipment-agent", "CHECK_SHIPMENT")
    ev = await _fetch(ctx, "shipment-agent", "get_shipment", order_id=order_id)
    if ev is None:
        _handoff(ctx, "shipment-agent", "SHIPMENT_LOOKUP_FAILED")
        return
    if not _found(ev["data"]):
        _handoff(ctx, "shipment-agent", "SHIPMENT_NOT_FOUND")
        return
    facts = _delivery_facts(ctx)
    code = ("DELIVERED_LATE" if facts.get("late") else
            "DELIVERED_ON_TIME" if facts.get("delivered_day") else "NOT_DELIVERED")
    _handoff(ctx, "shipment-agent", code, {"conflicts": len(facts.get("conflicts", []))})


async def _policy_agent(ctx: CaseContext, topic: str) -> dict[str, Any] | None:
    _assign(ctx, "policy-agent", f"GET_POLICY_{topic.upper()}")
    ev = await _fetch(ctx, "policy-agent", "get_policy", key=f"policy:{topic}", topic=topic)
    _handoff(ctx, "policy-agent", f"POLICY_{topic.upper()}_" + ("OK" if ev else "FAILED"))
    return ev["data"] if ev else None


# ---------------------------------------------------------------------------
# Tính toán sự kiện từ evidence (thuần luật, không LLM)
# ---------------------------------------------------------------------------


def _items(ctx: CaseContext) -> list[dict[str, Any]]:
    data = ctx.data("get_order_items")
    return list(data.get("items", [])) if _found(data) else []


def _payment_facts(ctx: CaseContext) -> dict[str, Any]:
    data = ctx.data("get_payments")
    pays = list(data.get("payments", [])) if _found(data) else []
    captured = [p for p in pays if p.get("status") == "captured"]
    items = _items(ctx)
    order_total = _money(sum(i["price"] + i["freight_value"] for i in items))
    paid = _money(sum(p["payment_value"] for p in captured))
    # Trùng = cùng authorization_id VÀ cùng số tiền (policy payments.duplicate_capture).
    groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for p in captured:
        groups.setdefault((p["authorization_id"], p["payment_value"]), []).append(p)
    duplicates = [extra for g in groups.values() if len(g) > 1
                  for extra in sorted(g, key=lambda p: p["payment_sequential"])[1:]]
    # So với tiền hàng + phí ship chỉ có nghĩa khi đơn có item (unavailable không có item).
    overcharge = _money(paid - order_total) if items and not duplicates else 0.0
    split_ok = (len(captured) >= 2 and not duplicates and items
                and abs(paid - order_total) <= MONEY_EPS)
    return {"captured": captured, "paid": paid, "order_total": order_total,
            "duplicates": duplicates, "overcharge": overcharge, "split_ok": bool(split_ok)}


def _delivery_facts(ctx: CaseContext) -> dict[str, Any]:
    order, ship = ctx.data("get_order") or {}, ctx.data("get_shipment")
    if not _found(ship):
        return {}
    items = _items(ctx)
    conflicts = []
    pairs = (  # (field, nguồn order, giá trị order, nguồn shipment, giá trị shipment)
        ("delivered_at", "order.order_delivered_customer_date",
         order.get("order_delivered_customer_date"), "shipment.delivered_at",
         ship.get("delivered_at")),
        ("handed_to_carrier_at", "order.order_delivered_carrier_date",
         order.get("order_delivered_carrier_date"), "shipment.handed_to_carrier_at",
         ship.get("handed_to_carrier_at")),
        ("estimated_delivery_date", "order.order_estimated_delivery_date",
         order.get("order_estimated_delivery_date"), "shipment.estimated_delivery_date",
         ship.get("estimated_delivery_date")),
    )
    for name, src_a, a, src_b, b in pairs:
        if a and b and _day(a) != _day(b):
            conflicts.append({"field": name, "sources": [src_a, src_b]})
    # Nguồn ngày giao: theo policy data_sources, carrier tracking (shipment) được ưu tiên.
    delivered_day = _day(ship.get("delivered_at"))
    estimated_day = _day(order.get("order_estimated_delivery_date")
                         or ship.get("estimated_delivery_date"))
    late = bool(delivered_day and estimated_day and delivered_day > estimated_day)
    limit = max((i["shipping_limit_date"] for i in items), default=None)
    handed = ship.get("handed_to_carrier_at")
    seller_fault = bool(limit and handed and handed > limit)
    days_late = 0
    if late:
        delta = datetime.fromisoformat(delivered_day) - datetime.fromisoformat(estimated_day)
        days_late = delta.days
    return {"delivered_day": delivered_day, "late": late, "days_late": days_late,
            "seller_fault": seller_fault, "conflicts": conflicts}


# ---------------------------------------------------------------------------
# 4. Coordinator: chọn primary_issue từ evidence
# ---------------------------------------------------------------------------


def _candidates(ctx: CaseContext) -> list[str]:
    """Mọi vấn đề mà EVIDENCE chứng minh được, theo thứ tự ưu tiên nghiệp vụ."""
    order = ctx.data("get_order") or {}
    status = order.get("order_status")
    pay = _payment_facts(ctx)
    found: list[str] = []
    refunds = (ctx.data("get_refunds") or {}).get("refunds", [])
    if any(r.get("status") == "failed" for r in refunds):
        found.append("refund_failed")
    if any(r.get("status") == "pending" for r in refunds):
        found.append("refund_pending")
    if status == "canceled" and pay["paid"] > 0 and not refunds:
        found.append("canceled_order_paid")
    if status == "unavailable" and pay["paid"] > 0 and not refunds:
        found.append("unavailable_order_paid")
    if pay["duplicates"]:
        found.append("duplicate_charge")
    if pay["overcharge"] > MONEY_EPS:
        found.append("payment_mismatch")
    delivery = _delivery_facts(ctx)
    if delivery.get("late"):
        found.append("late_delivery_seller" if delivery["seller_fault"]
                     else "late_delivery_logistics")
    if pay["split_ok"]:
        found.append("valid_split_payment")
    return found


def _choose_issue(ctx: CaseContext, claim: Claim) -> tuple[str, str]:
    """Trả (issue, lý_do). Lời khai chỉ dùng để chọn giữa các phát hiện có evidence."""
    found = _candidates(ctx)
    family = CLAIM_FAMILY.get(claim.category, set())
    matched = [i for i in found if i in family]
    if matched:
        return matched[0], "MATCHES_CLAIM"
    # valid_split chỉ là "không có lỗi" khi khách kêu về tiền; ngoài ra không phải vấn đề chính.
    real = [i for i in found if i != "valid_split_payment"]
    if real:
        return real[0], "EVIDENCE_DIFFERS_FROM_CLAIM"
    if claim.category in DELIVERY_CLAIMS and _delivery_facts(ctx).get("delivered_day"):
        return "unsupported_claim", "DELIVERED_ON_TIME"
    if claim.category in CHARGE_CLAIMS and _payment_facts(ctx)["captured"] and _items(ctx):
        return "unsupported_claim", "PAYMENTS_MATCH_ORDER_TOTAL"
    return "insufficient_evidence", "NO_ISSUE_PROVEN"


# ---------------------------------------------------------------------------
# 5. Policy: tiền hoàn, trách nhiệm, hành động
# ---------------------------------------------------------------------------


def _sellers(ctx: CaseContext) -> list[str]:
    return list(dict.fromkeys(i["seller_id"] for i in _items(ctx)))


async def _decide(ctx: CaseContext, claim: Claim) -> Decision:
    order_id = ctx.case["referenced_order_ids"][0]
    order = ctx.data("get_order") or {}
    delivery = _delivery_facts(ctx)
    conflicts: list[dict[str, Any]] = []

    # Xung đột nguồn: hỏi policy data_sources trước khi dùng ngày giao để kết luận.
    if delivery.get("conflicts"):
        rule = await _policy_agent(ctx, "data_sources")
        text = str((rule or {}).get("delivery_date", "")).lower()
        carrier_wins = "carrier" in text and "authoritative" in text
        for c in delivery["conflicts"]:
            conflicts.append({
                "field": c["field"], "sources": c["sources"],
                "selected_source": c["sources"][1] if carrier_wins else None,
                "resolution_code": ("CARRIER_TRACKING_AUTHORITATIVE" if carrier_wins
                                    else "UNRESOLVED_NEEDS_REVIEW"),
            })
        source_code = "DATA_SOURCE_SHIPMENT" if carrier_wins else "DATA_SOURCE_UNKNOWN"
        ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                       decision_code=source_code,
                       evidence_refs=[r for r in [ctx.ref("policy:data_sources")] if r])

    issue, reason = _choose_issue(ctx, claim)
    if issue == "insufficient_evidence":
        return Decision("insufficient_evidence", "needs_investigation", 0.3, reason,
                        [{"party_type": "unknown", "party_id": None}], [],
                        ["ESCALATE_TO_MANUAL_REVIEW"], ["get_order", "get_payments"],
                        conflicts, "insufficient_evidence")

    if issue == "unsupported_claim":
        topic = "late_delivery" if claim.category in DELIVERY_CLAIMS else "payments"
        await _policy_agent(ctx, topic)
        keys = (["get_order", "get_shipment"] if topic == "late_delivery"
                else ["get_payments", "get_order_items"])
        ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                       decision_code=f"CLAIM_CONTRADICTED_{reason}",
                       evidence_refs=[r for r in [ctx.ref(f"policy:{topic}")] if r])
        party = {"party_type": "customer", "party_id": order.get("customer_id")}
        return Decision("unsupported_claim", "no_action", 0.8, "CLAIM_CONTRADICTED_BY_EVIDENCE",
                        [party], [], ["INFORM_CUSTOMER_WITH_EVIDENCE"],
                        keys + [f"policy:{topic}"], conflicts, "unsupported")

    topic = POLICY_TOPIC[issue]
    policy = await _policy_agent(ctx, topic)
    missing = [k for k in POLICY_REQUIRED_KEYS[issue] if not policy or k not in policy]
    pay = _payment_facts(ctx)
    lines: list[dict[str, Any]] = []
    status, confidence = "action_required", 0.9
    verdict = "supported"

    if issue in ("canceled_order_paid", "unavailable_order_paid"):
        # policy refund: hoàn toàn bộ số đã capture; refund_line_entity cho biết entity_id.
        entity_field = (policy or {}).get("refund_line_entity", "order_id")
        entity = order_id if entity_field == "order_id" else None
        lines = [{"reason_code": "CANCELED_ORDER_REFUND" if issue == "canceled_order_paid"
                  else "UNAVAILABLE_ORDER_REFUND", "amount_brl": pay["paid"], "entity_id": entity}]
        if issue == "canceled_order_paid":
            cause, parties = "CANCELED_ORDER_PAYMENT_CAPTURED", [
                {"party_type": "platform", "party_id": None}]
        else:
            sellers = _sellers(ctx) or [None]
            cause, parties = "ITEM_UNAVAILABLE_PAYMENT_CAPTURED", [
                {"party_type": "seller", "party_id": s} for s in sellers]
        actions = ["REFUND_CAPTURED_AMOUNT"]
        if claim.claimed_amount is not None and abs(claim.claimed_amount - pay["paid"]) > MONEY_EPS:
            verdict = "partially_supported"
    elif issue == "duplicate_charge":
        lines = [{"reason_code": "DUPLICATE_CAPTURE", "amount_brl": p["payment_value"],
                  "entity_id": p["payment_reference"]} for p in pay["duplicates"]]
        cause = "DUPLICATE_CAPTURE_SAME_AUTHORIZATION"
        parties = [{"party_type": "payment_provider", "party_id": None}]
        actions = ["REFUND_DUPLICATE_CAPTURE"]
    elif issue == "payment_mismatch":
        captured = pay["captured"]
        entity = captured[0]["payment_reference"] if len(captured) == 1 else order_id
        lines = [{"reason_code": "OVERCHARGE_DIFFERENCE", "amount_brl": pay["overcharge"],
                  "entity_id": entity}]
        cause = "CAPTURED_ABOVE_ORDER_TOTAL"
        parties = [{"party_type": "payment_provider", "party_id": None}]
        actions = ["REFUND_OVERCHARGE_DIFFERENCE"]
    elif issue == "valid_split_payment":
        status, cause = "no_action", "VALID_SPLIT_PAYMENT"
        parties = [{"party_type": "customer", "party_id": order.get("customer_id")}]
        actions = ["EXPLAIN_SPLIT_PAYMENT"]
        verdict = "unsupported"
    elif issue in ("late_delivery_seller", "late_delivery_logistics"):
        freight = _money(sum(i["freight_value"] for i in _items(ctx)))
        lines = [{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND", "amount_brl": freight,
                  "entity_id": order_id}]
        if issue == "late_delivery_seller":
            cause = "SELLER_LATE_HANDOFF_TO_CARRIER"
            parties = [{"party_type": "seller", "party_id": s} for s in _sellers(ctx) or [None]]
            actions = ["REFUND_FREIGHT", "NOTIFY_SELLER_SLA_BREACH"]
        else:
            ship = ctx.data("get_shipment") or {}
            cause = "CARRIER_DELIVERED_AFTER_ESTIMATE"
            parties = [{"party_type": "logistics_provider", "party_id": ship.get("carrier_id")}]
            actions = ["REFUND_FREIGHT", "ESCALATE_TO_CARRIER"]
        if conflicts:
            confidence = 0.85
        if claim.claimed_days_late and delivery.get("days_late", 0) < claim.claimed_days_late:
            verdict = "partially_supported"  # khách phóng đại số ngày trễ
    elif issue == "refund_pending":
        refund = next(r for r in (ctx.data("get_refunds") or {})["refunds"]
                      if r.get("status") == "pending")
        days = int((policy or {}).get("processing_days", 0))
        deadline = _parse_dt(refund["requested_at"]) + timedelta(days=days)
        within = _parse_dt(ctx.case["received_at"]) <= deadline
        cause = "REFUND_WITHIN_SLA" if within else "REFUND_PAST_SLA"
        parties = [{"party_type": "platform", "party_id": None}]
        actions = ["INFORM_CUSTOMER_REFUND_ETA"]
        status = "no_action" if within else "needs_investigation"
        confidence = 0.85 if within else 0.5
    else:  # refund_failed
        failed = [r for r in (ctx.data("get_refunds") or {})["refunds"]
                  if r.get("status") == "failed"]
        lines = [{"reason_code": "REFUND_REISSUE", "amount_brl": r["amount"],
                  "entity_id": r["refund_id"]} for r in failed]
        cause = "REFUND_FAILED_AT_PAYMENT_PROVIDER"
        parties = [{"party_type": "payment_provider", "party_id": None}]
        actions = ["REISSUE_REFUND"]

    if reason == "EVIDENCE_DIFFERS_FROM_CLAIM":
        confidence, verdict = min(confidence, 0.7), "partially_supported"
    if missing:  # policy không trả luật cần thiết -> không được tự áp luật
        status, confidence = "needs_investigation", min(confidence, 0.4)
    ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                   decision_code=(f"RULE_{cause}" if not missing else "POLICY_RULE_MISSING")[:80],
                   evidence_refs=[r for r in [ctx.ref(f"policy:{topic}")] if r])
    keys = [DOMAIN_TOOL[d] for d in REQUIRED_DOMAINS[issue]] + [f"policy:{topic}"]
    if conflicts:
        keys.append("policy:data_sources")
    return Decision(issue, status, confidence, cause, parties, lines, actions, keys,
                    conflicts, verdict)


# ---------------------------------------------------------------------------
# Ghép output theo schema l3a-output-v2
# ---------------------------------------------------------------------------


def _build_output(ctx: CaseContext, d: Decision) -> dict[str, Any]:
    refs = [r for r in (ctx.ref(k) for k in d.cite_keys) if r]
    refs = list(dict.fromkeys(refs))[:30]
    items = _items(ctx)
    ship = ctx.data("get_shipment")
    pays = ((ctx.data("get_payments") or {}).get("payments", [])
            if _found(ctx.data("get_payments")) else [])
    order_found = _found(ctx.data("get_order"))
    total = _money(sum(line["amount_brl"] for line in d.refund_lines))
    output: dict[str, Any] = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.cid,
        "assessment": {"primary_issue": d.issue, "case_status": d.status,
                       "confidence": round(d.confidence, 2)},
        "affected_entities": {
            "order_ids": ctx.case["referenced_order_ids"][:1] if order_found else [],
            "item_ids": [i["item_id"] for i in items][:20],
            "seller_ids": _sellers(ctx)[:20],
            "payment_references": list(dict.fromkeys(p["payment_reference"] for p in pays))[:20],
            "shipment_ids": [ship["shipment_id"]] if _found(ship) and ship.get("shipment_id")
            else [],
        },
        "claim_assessments": [{
            "claim_id": "CLAIM_1", "verdict": d.claim_verdict,
            "confidence": round(d.confidence, 2), "evidence_refs": refs,
        }],
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": d.cause_code, "rank": 1}],
            "responsible_parties": d.parties[:5],
        },
        "evidence_refs": refs,
        "data_conflicts": d.conflicts[:5],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": total,
                                 "refund_lines": d.refund_lines[:10]},
        "resolution_actions": list(dict.fromkeys(d.actions))[:8],
    }
    return output


# ---------------------------------------------------------------------------
# 6. Verifier: không gọi tool, chỉ kiểm invariant; trượt thì hạ cấp
# ---------------------------------------------------------------------------


def _verify(ctx: CaseContext, output: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    fin, assess = output["financial_resolution"], output["assessment"]
    lines_total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(lines_total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_LINES_SUM_MISMATCH")
    if not set(output["evidence_refs"]) <= ctx.received_refs:
        problems.append("REF_NOT_ISSUED_IN_CASE")
    if not output["evidence_refs"]:
        problems.append("NO_EVIDENCE_CITED")
    if assess["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if assess["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if assess["primary_issue"] == "insufficient_evidence" and (
            assess["confidence"] > 0.4 or fin["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if fin["recommended_refund_brl"] > 0 and not any(
            ctx.ref(k) in output["evidence_refs"] for k in ctx.evidence if k.startswith("policy:")):
        problems.append("REFUND_WITHOUT_POLICY")
    if ctx.failures:
        problems.append("SOURCE_UNAVAILABLE")
    order_ids = set(output["affected_entities"]["order_ids"])
    if not order_ids <= set(ctx.case.get("referenced_order_ids", [])):
        problems.append("ENTITY_OUTSIDE_CASE")
    return problems


def _downgrade(output: dict[str, Any], problems: list[str]) -> None:
    """Hạ cấp: giữ nguyên evidence và luận điểm, chỉ hạ trạng thái và độ tin cậy."""
    output["assessment"]["case_status"] = "needs_investigation"
    output["assessment"]["confidence"] = min(output["assessment"]["confidence"], 0.3)
    for claim in output.get("claim_assessments", []):
        claim["confidence"] = min(claim["confidence"], 0.3)
    if "ESCALATE_TO_MANUAL_REVIEW" not in output["resolution_actions"]:
        output["resolution_actions"] = (output["resolution_actions"] + [
            "ESCALATE_TO_MANUAL_REVIEW"])[-8:]
    causes = output["root_cause_analysis"]["ranked_causes"]
    if len(causes) < 5:
        causes.append({"cause_code": f"VERIFIER_{problems[0]}"[:80], "rank": len(causes) + 1})


# ---------------------------------------------------------------------------
# Điểm vào: coordinator
# ---------------------------------------------------------------------------


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case, gateway, trace)
    order_ids = case.get("referenced_order_ids") or []

    # 1. Đọc lời khách song song với tra đơn (LLM chậm hơn MCP nhiều).
    _assign(ctx, "intake-agent", "READ_COMPLAINT")
    intake = asyncio.create_task(_intake_agent(ctx))

    if not order_ids:
        claim = await intake
        decision = Decision("insufficient_evidence", "needs_investigation", 0.2,
                            "NO_ORDER_REFERENCED", [{"party_type": "unknown", "party_id": None}],
                            [], ["ESCALATE_TO_MANUAL_REVIEW"], [], [], "insufficient_evidence")
    else:
        order_id = order_ids[0]  # chỉ dùng id của case, không bao giờ dùng id do LLM đọc ra
        state = await _order_agent(ctx, order_id)
        claim = await intake
        if state != "found":
            # Đơn không tồn tại: evidence found=false là bằng chứng của sự vắng mặt.
            decision = Decision(
                "insufficient_evidence", "needs_investigation", 0.3,
                "ORDER_NOT_FOUND" if state == "not_found" else "ORDER_LOOKUP_FAILED",
                [{"party_type": "unknown", "party_id": None}], [],
                ["ESCALATE_TO_MANUAL_REVIEW"], ["get_order"], [], "insufficient_evidence")
        else:
            status = (ctx.data("get_order") or {}).get("order_status")
            jobs = [_payment_agent(ctx, order_id)]
            if status in ("canceled", "unavailable") or claim.category in (
                    "REFUND_NOT_RECEIVED", "CANCELED_CHARGED"):
                jobs.append(_refund_agent(ctx, order_id))
            if status not in ("canceled", "unavailable") or claim.category in DELIVERY_CLAIMS:
                jobs.append(_shipment_agent(ctx, order_id))
            await asyncio.gather(*jobs)
            decision = await _decide(ctx, claim)
        if claim.source != "rule_fallback" and not claim.agree_with_rules:
            decision.confidence = max(0.0, decision.confidence - 0.05)

    output = _build_output(ctx, decision)

    # 6. Verifier
    _assign(ctx, "verifier", "VERIFY_OUTPUT")
    problems = _verify(ctx, output)
    if problems:
        _downgrade(output, problems)
    trace.emit(case_id=ctx.cid, event_type="verification_completed", actor="verifier",
               target="coordinator",
               decision_code=("PASS" if not problems else "DOWNGRADED_" + "+".join(problems))[:80],
               evidence_refs=output["evidence_refs"][:20],
               attributes={"checks_failed": len(problems), "claim_source": claim.source})
    ctx.gateway.forget_case(ctx.cid)
    return output
