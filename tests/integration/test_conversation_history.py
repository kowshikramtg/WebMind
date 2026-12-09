"""Conversation history: ownership, tenant isolation, re-authorization of stored answers, interruption."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from tests.conftest import token
from tests.integration.test_orchestration_engines import ScriptedLLM, _rt

from webmind.api.app import create_app

STAFF = token("emp-1", ["employee"])
STAFF_DOWNGRADED = token("emp-1", ["public"])  # the same person after losing the staff role
OTHER = token("emp-2", ["employee"])
QUESTION = "What is the leave policy for staff?"


@pytest.fixture
def client(runtime):
    with TestClient(create_app(runtime=runtime)) as c:
        yield c


def auth(tok):
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def ask(client, message, tok, conversation_id=None):
    r = client.post("/v1/chat", json={"message": message, "conversation_id": conversation_id}, headers=auth(tok))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_conversation_is_listed_and_read_back_with_its_citations(client):
    first = ask(client, QUESTION, STAFF)
    assert first["citations"], "the demo handbook should be cited"
    ask(client, "What is the expense policy?", STAFF, first["conversation_id"])
    listing = client.get("/v1/conversations", headers=auth(STAFF)).json()["items"]
    assert [c["id"] for c in listing] == [first["conversation_id"]]
    assert listing[0]["title"] == QUESTION and listing[0]["messages"] == 4
    conv = client.get(f"/v1/conversations/{first['conversation_id']}", headers=auth(STAFF)).json()
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant", "user", "assistant"]
    cited = conv["messages"][1]
    assert cited["citations"][0]["resource_id"] == first["citations"][0]["resource_id"]
    assert not cited["withheld"] and not cited["interrupted"]


def test_other_users_cannot_list_read_or_delete_it_and_the_answer_is_the_same_as_for_a_missing_id(client):
    cid = ask(client, QUESTION, STAFF)["conversation_id"]
    assert client.get("/v1/conversations", headers=auth(OTHER)).json()["items"] == []
    mine = client.get(f"/v1/conversations/{cid}", headers=auth(OTHER))
    missing = client.get("/v1/conversations/" + "0" * 32, headers=auth(OTHER))
    assert (mine.status_code, mine.json()) == (missing.status_code, missing.json()) == (404, mine.json())
    assert client.delete(f"/v1/conversations/{cid}", headers=auth(OTHER)).status_code == 404
    assert client.get(f"/v1/conversations/{cid}", headers=auth(STAFF)).status_code == 200  # untouched


def test_anonymous_visitors_have_no_history_and_cannot_read_by_id(client):
    anon = ask(client, "What are the tuition fees?", None)
    assert client.get("/v1/conversations").status_code == 403
    assert client.get(f"/v1/conversations/{anon['conversation_id']}").status_code == 403
    assert client.delete(f"/v1/conversations/{anon['conversation_id']}").status_code == 403


async def test_a_user_of_another_tenant_cannot_see_it_even_with_the_same_user_id(runtime):
    owner = runtime.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["employee"], authenticated=True)
    resp = await runtime.orchestrator.chat(owner, QUESTION)
    foreign = runtime.policy.build_principal(tenant_id="acme", user_id="emp-1", roles=["employee"], authenticated=True)
    hist = runtime.orchestrator.history
    assert hist.list(foreign) == []
    assert hist.get(foreign, resp.conversation_id) is None
    assert hist.delete(foreign, resp.conversation_id) is False
    assert hist.get(owner, resp.conversation_id) is not None


def test_an_answer_built_from_a_source_the_user_lost_access_to_is_withheld(client):
    cid = ask(client, QUESTION, STAFF)["conversation_id"]
    before = client.get(f"/v1/conversations/{cid}", headers=auth(STAFF)).json()["messages"][1]
    assert "26 days" in before["content"] or before["citations"]
    after = client.get(f"/v1/conversations/{cid}", headers=auth(STAFF_DOWNGRADED)).json()["messages"][1]
    assert after["withheld"] and after["citations"] == [] and after["navigation"] == []
    assert "26 days" not in after["content"] and "handbook" not in after["content"].lower()


def test_citations_in_history_are_the_stored_citations_not_regenerated(client, runtime):
    cid = ask(client, QUESTION, STAFF)["conversation_id"]
    from sqlalchemy import select

    from webmind.storage.models import ConversationMessage

    with runtime.db.session() as s:
        stored = s.execute(
            select(ConversationMessage.meta).where(
                ConversationMessage.conversation_id == cid, ConversationMessage.role == "assistant"
            )
        ).scalar_one()
    served = client.get(f"/v1/conversations/{cid}", headers=auth(STAFF)).json()["messages"][1]["citations"]
    assert served == stored["citations"]


def test_deleting_removes_the_conversation_and_its_messages(client, runtime):
    cid = ask(client, QUESTION, STAFF)["conversation_id"]
    assert client.delete(f"/v1/conversations/{cid}", headers=auth(STAFF)).status_code == 204
    assert client.get(f"/v1/conversations/{cid}", headers=auth(STAFF)).status_code == 404
    from sqlalchemy import func, select

    from webmind.storage.models import ConversationMessage

    with runtime.db.session() as s:
        assert s.execute(select(func.count()).where(ConversationMessage.conversation_id == cid)).scalar() == 0


def test_a_conversation_with_no_messages_is_not_listed(client):
    client.post("/v1/chat/stream", json={"message": ""}, headers=auth(STAFF))
    assert client.get("/v1/conversations", headers=auth(STAFF)).json()["items"] == []


def test_pre_existing_messages_without_metadata_still_read_fine(client, runtime):
    cid = ask(client, QUESTION, STAFF)["conversation_id"]
    from sqlalchemy import update

    from webmind.storage.models import ConversationMessage

    with runtime.db.session() as s:
        s.execute(update(ConversationMessage).values(meta=None))
    msgs = client.get(f"/v1/conversations/{cid}", headers=auth(STAFF)).json()["messages"]
    assert msgs[1]["citations"] == [] and not msgs[1]["withheld"] and msgs[1]["content"]


# -- citation integrity -------------------------------------------------------------------------------


async def test_citations_never_name_a_source_that_was_not_retrieved_and_authorized(demo_dir):
    plan = {"intent": "document_qa", "calls": [{"tool": "search_documents", "arguments": {"query": "leave policy"}}]}
    llm = ScriptedLLM(plan=plan, answer="Staff accrue 26 days [1]. Also see [9] and [2].")
    rt = await _rt(demo_dir, llm)
    try:
        anon = rt.identity.anonymous()
        res = await rt.orchestrator.chat(anon, QUESTION)
        authorized = set(rt.retriever.accessible_resource_ids(anon))
        assert all(c.resource_id in authorized for c in res.citations)
        assert not any("staff-handbook" in (c.url or "") for c in res.citations)  # restricted: never reachable
        assert "[9]" not in res.answer
    finally:
        await rt.close()


# -- interruption -------------------------------------------------------------------------------------


class SlowLLM(ScriptedLLM):
    async def stream(self, messages, *, temperature=None, max_tokens=None):
        yield "Staff accrue 26 days [1] "
        await asyncio.sleep(30)  # the client goes away while the model is still generating
        yield "of annual leave."


async def test_a_stopped_stream_keeps_the_question_and_partial_answer_marked_interrupted(demo_dir):
    plan = {"intent": "document_qa", "calls": [{"tool": "search_documents", "arguments": {"query": "leave policy"}}]}
    rt = await _rt(demo_dir, SlowLLM(plan=plan))
    try:
        user = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["employee"], authenticated=True)
        stream = rt.orchestrator.chat_stream(user, QUESTION)
        conversation_id = None
        async for ev in stream:
            if ev["type"] == "plan":
                conversation_id = ev["conversation_id"]
            if ev["type"] == "token":
                break
        await stream.aclose()  # what the server does when the client disconnects
        conv = rt.orchestrator.history.get(user, conversation_id)
        assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]
        partial = conv["messages"][1]
        assert partial["interrupted"] and "26 days" in partial["content"]
        assert "[1]" not in partial["content"] and partial["citations"] == []
    finally:
        await rt.close()


async def test_an_interrupted_anonymous_stream_stores_nothing(demo_dir):
    plan = {"intent": "document_qa", "calls": [{"tool": "search_documents", "arguments": {"query": "tuition fees"}}]}
    rt = await _rt(demo_dir, SlowLLM(plan=plan))
    try:
        anon = rt.identity.anonymous()
        stream = rt.orchestrator.chat_stream(anon, "What are the tuition fees?")
        async for ev in stream:
            if ev["type"] == "token":
                break
        await stream.aclose()
        from sqlalchemy import func, select

        from webmind.storage.models import ConversationMessage

        with rt.db.session() as s:
            assert s.execute(select(func.count()).select_from(ConversationMessage)).scalar() == 0
    finally:
        await rt.close()


# -- fail closed: answers derive from more than their citations ---------------------------------------


async def test_an_interrupted_answer_is_withheld_when_the_source_is_no_longer_readable(demo_dir):
    plan = {"intent": "document_qa", "calls": [{"tool": "search_documents", "arguments": {"query": "leave policy"}}]}
    rt = await _rt(demo_dir, SlowLLM(plan=plan))
    try:
        user = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["employee"], authenticated=True)
        stream = rt.orchestrator.chat_stream(user, QUESTION)
        cid = None
        async for ev in stream:
            cid = ev.get("conversation_id", cid)
            if ev["type"] == "token":
                break
        await stream.aclose()
        demoted = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["public"], authenticated=True)
        before = rt.orchestrator.history.get(user, cid)["messages"][1]
        after = rt.orchestrator.history.get(demoted, cid)["messages"][1]
        assert before["interrupted"] and "26 days" in before["content"] and not before["withheld"]
        assert after["withheld"] and "26 days" not in after["content"]
    finally:
        await rt.close()


async def test_an_answer_is_withheld_when_an_uncited_passage_it_was_given_is_no_longer_readable(demo_dir):
    plan = {"intent": "document_qa", "calls": [{"tool": "search_documents", "arguments": {"query": "leave policy"}}]}
    # the model cites nothing the user could verify, but it was given the handbook passage
    rt = await _rt(demo_dir, ScriptedLLM(plan=plan, answer="Staff accrue 26 days of leave."))
    try:
        user = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["employee"], authenticated=True)
        resp = await rt.orchestrator.chat(user, QUESTION)
        demoted = rt.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["public"], authenticated=True)
        shown = rt.orchestrator.history.get(demoted, resp.conversation_id)["messages"][1]
        assert shown["withheld"] and "26 days" not in shown["content"]
    finally:
        await rt.close()


async def test_a_dataset_answer_is_withheld_when_the_readers_roles_changed(runtime):
    staff = runtime.policy.build_principal(
        tenant_id="default",
        user_id="emp-1",
        roles=["employee"],
        attributes={"department": "research"},
        authenticated=True,
    )
    resp = await runtime.orchestrator.chat(staff, "What is the average budget by department?")
    assert resp.table is not None
    hist = runtime.orchestrator.history
    same = hist.get(staff, resp.conversation_id)["messages"][1]
    assert not same["withheld"] and same["content"] == resp.answer
    changed = runtime.policy.build_principal(tenant_id="default", user_id="emp-1", roles=["public"], authenticated=True)
    assert hist.get(changed, resp.conversation_id)["messages"][1]["withheld"]
    moved = runtime.policy.build_principal(
        tenant_id="default",
        user_id="emp-1",
        roles=["employee"],
        attributes={"department": "finance"},
        authenticated=True,
    )
    assert hist.get(moved, resp.conversation_id)["messages"][1]["withheld"]  # attributes drive row filters
