"""Ticket views: flattening calls, filtering and the dashboard summary."""
from fastapi.testclient import TestClient

from app import tickets
from app.main import create_app
from app.store import Store


def call(cid, status, category, languages, llm=(1000,), fields=None, turns=1):
    messages = [{"role": "assistant", "content": "Hello"}]
    for i in range(turns):
        messages.append({"role": "user", "content": "hi", "language": languages[i % len(languages)]})
        messages.append({"role": "assistant", "content": "ok", "language": languages[i % len(languages)],
                         "meta": {"llm_ms": llm[i % len(llm)]}})
    return {"id": cid, "created_at": "2026-12-01T00:00:00+00:00", "version": 1, "ended": False, "messages": messages,
            "ticket": {"category": category, "status": status, "summary": f"{category} summary",
                       "fields": fields or {}, "sources": [{"id": 1, "title": "Filters"}], "engine": "hosted-llm"}}


def test_to_ticket_flattens_a_call():
    t = tickets.to_ticket(call("a", "needs_human", "Technician delay", ["hi-IN", "te-IN"], llm=(1000, 3000), turns=2))
    assert t["languages"] == ["hi-IN", "te-IN"] and t["customer_turns"] == 2
    assert t["median_llm_ms"] == 2000 and t["sources"] == ["Filters"]


def test_greeting_only_call_has_no_languages_or_latency():
    t = tickets.to_ticket(call("b", "open", "Unclassified", ["en-IN"], turns=0))
    assert t["languages"] == [] and t["median_llm_ms"] is None and t["customer_turns"] == 0


def test_filters_and_search():
    all_tickets = [tickets.to_ticket(c) for c in [
        call("a", "needs_human", "Technician delay", ["hi-IN"], fields={"booking_id": "CD1042"}),
        call("b", "open", "Filter replacement", ["en-IN"]),
        call("c", "resolved", "Filter replacement", ["te-IN"]),
    ]]
    assert [t["call_id"] for t in tickets.filter_tickets(all_tickets, status="needs_human")] == ["a"]
    assert [t["call_id"] for t in tickets.filter_tickets(all_tickets, category="Filter replacement")] == ["b", "c"]
    assert [t["call_id"] for t in tickets.filter_tickets(all_tickets, language="te-IN")] == ["c"]
    assert [t["call_id"] for t in tickets.filter_tickets(all_tickets, query="cd1042")] == ["a"]


def test_summary_counts_only_real_conversations():
    summary = tickets.summarize([tickets.to_ticket(c) for c in [
        call("a", "needs_human", "Technician delay", ["hi-IN"], llm=(1500,)),
        call("b", "open", "Filter replacement", ["en-IN", "hi-IN"], llm=(500,), turns=2),
        call("c", "open", "Unclassified", ["en-IN"], turns=0),
    ]])
    assert summary["total"] == 2
    assert summary["by_status"] == {"needs_human": 1, "open": 1, "resolved": 0}
    assert summary["by_language"] == {"hi-IN": 2, "en-IN": 1}
    assert summary["median_llm_ms"] == 1000


def test_ticket_endpoints(tmp_path, monkeypatch):
    for name in ("OPENROUTER_API_KEY", "OPENROUTER", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app(Store(f"sqlite:///{tmp_path / 't.db'}"))) as client:
        revision = client.get("/api/business").json()["revision"]
        client.post("/api/business/publish", json={"revision": revision})
        first = client.post("/api/calls").json()
        client.post(f"/api/calls/{first['id']}/turn", json={"text": "My technician did not arrive, booking ID CD1042", "revision": 0})
        client.post("/api/calls")
        listed = client.get("/api/tickets").json()
        assert len(listed) == 2
        human = client.get("/api/tickets", params={"status": "needs_human"}).json()
        assert [t["call_id"] for t in human] == [first["id"]] and human[0]["fields"]["booking_id"] == "CD1042"
        summary = client.get("/api/tickets/summary").json()
        assert summary["total"] == 1 and summary["by_status"]["needs_human"] == 1
