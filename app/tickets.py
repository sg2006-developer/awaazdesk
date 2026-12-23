"""Ticket views for the dashboard and for anyone integrating with AwaazDesk (CRM sync, reports).

A ticket is the structured side of a call: category, status, summary and collected fields, kept
up to date by every turn. These helpers flatten calls into tickets and aggregate them.
"""
from collections import Counter
from statistics import median

STATUSES = ("needs_human", "open", "resolved")


def to_ticket(call):
    ticket = call["ticket"]
    languages = sorted({m["language"] for m in call["messages"] if m["role"] == "user" and m.get("language")}
                       | {m["language"] for m in call["messages"][1:] if m["role"] == "assistant" and m.get("language")})
    llm_ms = [m["meta"]["llm_ms"] for m in call["messages"] if m["role"] == "assistant" and m.get("meta", {}).get("llm_ms") is not None]
    return {
        "call_id": call["id"],
        "created_at": call["created_at"],
        "config_version": call["version"],
        "ended": call["ended"],
        "category": ticket.get("category", "Unclassified"),
        "status": ticket.get("status", "open"),
        "summary": ticket.get("summary", ""),
        "fields": ticket.get("fields", {}),
        "sources": [s.get("title") for s in ticket.get("sources", [])],
        "engine": ticket.get("engine"),
        "languages": languages,
        "customer_turns": sum(m["role"] == "user" for m in call["messages"]),
        "median_llm_ms": round(median(llm_ms)) if llm_ms else None,
    }


def filter_tickets(tickets, status=None, category=None, language=None, query=None):
    query = (query or "").casefold().strip()
    result = []
    for t in tickets:
        if status and t["status"] != status:
            continue
        if category and t["category"] != category:
            continue
        if language and language not in t["languages"]:
            continue
        if query and query not in " ".join([t["summary"], t["category"], *map(str, t["fields"].values())]).casefold():
            continue
        result.append(t)
    return result


def summarize(tickets):
    """Counts for the dashboard header; only tickets with at least one customer turn count as conversations."""
    active = [t for t in tickets if t["customer_turns"]]
    latencies = [t["median_llm_ms"] for t in active if t["median_llm_ms"] is not None]
    return {
        "total": len(active),
        "by_status": {s: sum(t["status"] == s for t in active) for s in STATUSES},
        "by_category": dict(Counter(t["category"] for t in active).most_common()),
        "by_language": dict(Counter(lang for t in active for lang in t["languages"]).most_common()),
        "median_llm_ms": round(median(latencies)) if latencies else None,
    }
