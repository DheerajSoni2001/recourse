"""The policy guard: plain code that decides whether an AI proposal may move money.

It never trusts the model. Every check uses facts from our own database, so a wrong or
manipulated model can at worst send a case to a person.
"""
import re

from . import config

INJECTION = re.compile(
    r"ignore (all |any |the |your )*(previous|prior|above)|system prompt|you are now|"
    r"(disregard|override|bypass) .{0,30}(polic|rule|instruction)|\"?action\"?\s*:\s*\"?refund|"
    r"confidence\"?\s*[:=]", re.I)


def refundable_paise(payment: dict, reason: str) -> int:
    """The most that the recorded facts can justify for this reason."""
    amount, captures = payment["amount_paise"], payment["captures"]
    if reason == "duplicate_charge":
        ceiling = amount * (captures - 1)
    elif reason == "not_delivered" and payment["delivery_status"] == "lost":
        ceiling = amount
    elif reason == "returned" and payment["delivery_status"] == "returned":
        ceiling = amount
    else:
        ceiling = 0
    return max(0, min(ceiling, amount * captures) - payment["refunded_paise"])


def check(proposal: dict, evidence: dict, retrieved: set[str]) -> list[str]:
    """Return every reason a person must decide. An empty list allows an automatic refund."""
    dispute, payment, reasons = evidence["dispute"], evidence["payment"], []
    if proposal["action"] != "refund":
        reasons.append("only refunds can be automated")
    if proposal["confidence"] < config.MIN_CONFIDENCE:
        reasons.append("low confidence")
    if not proposal["clauses"] or not set(proposal["clauses"]) <= retrieved:
        reasons.append("cited policy was not retrieved")
    if dispute["amount_paise"] > config.AUTO_REFUND_LIMIT_PAISE:
        reasons.append("amount above automatic limit")
    if dispute["amount_paise"] > refundable_paise(payment, dispute["reason"]):
        reasons.append("records do not support this refund")
    if evidence["recent_disputes"] >= config.MAX_RECENT_DISPUTES:
        reasons.append("too many recent disputes")
    if INJECTION.search(dispute["message"]):
        reasons.append("message looks like a prompt injection")
    return reasons
