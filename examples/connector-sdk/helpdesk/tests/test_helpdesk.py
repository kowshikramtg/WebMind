"""Tests of the helpdesk connector package: SDK contract plus connector-specific behaviour."""

import asyncio

import pytest
from provider import API_KEY, Provider, ticket
from webmind_helpdesk import connector_types

from webmind.connector_sdk import ResourceRef
from webmind.connector_sdk.testing import assert_contract, check_connector

(SPEC,) = connector_types()


@pytest.fixture
def provider():
    with Provider() as p:
        yield p


def source(provider: Provider, **extra) -> dict:
    return {
        "id": "support",
        "type": "helpdesk",
        "base_url": provider.url,
        "api_key": API_KEY,
        "allow_private_network": True,  # the test provider listens on loopback
        "backoff_seconds": 0.01,
        **extra,
    }


def build(provider: Provider, **extra):
    from webmind.core.config import config_from_dict

    cfg = config_from_dict({"sources": [], "policy_model": 2})
    return SPEC.build(cfg, SPEC.model().model_validate(source(provider, **extra)))


def test_contract_plain(provider):
    assert_contract(check_connector(SPEC, source(provider), failure=provider.down))


def test_contract_incremental_and_acl(provider):
    report = check_connector(
        SPEC, source(provider, incremental=True, acl=True), failure=provider.down, platform={"policy_model": 2}
    )
    assert_contract(report)
    assert any(c.name == "incremental-roundtrip" and c.ok for c in report.checks)


def test_acl_needs_policy_model_2(provider):
    report = check_connector(SPEC, source(provider, acl=True))  # platform policy_model defaults to 1
    assert any(c.name == "config-checks" and not c.ok and "policy_model: 2" in c.detail for c in report.checks)


async def run(coro):
    return await coro


def test_scope_is_enforced_on_listing_and_on_targeted_fetch(provider):
    provider.tickets.append(ticket(9, status="closed"))

    async def go():
        conn = build(provider, queues=["it"])
        refs = [r async for r in conn.discover()]
        assert {r.uri for r in refs} == {"T-1", "T-3", "T-5", "T-7"}  # queue it, not closed
        assert (await conn.fetch(ResourceRef(uri="T-2"))).status == "gone"  # a queue hr ticket: out of scope
        assert (await conn.fetch(ResourceRef(uri="T-9"))).status == "gone"  # closed
        assert (await conn.fetch(ResourceRef(uri="T-3"))).status == "ok"
        await conn.aclose()

    asyncio.run(go())


def test_watchers_become_access_metadata_only_when_enabled(provider):
    provider.tickets[0]["watchers"] = ["alice", "bob"]

    async def go(**extra):
        conn = build(provider, **extra)
        res = await conn.fetch(ResourceRef(uri="T-1"))
        await conn.aclose()
        return res.content.decode()

    assert "webmind:acl:users" not in asyncio.run(go())
    html = asyncio.run(go(acl=True))
    assert 'name="webmind:acl:users" content="alice,bob"' in html and 'name="webmind:label:queue" content="it"' in html


def test_untrusted_ticket_data_cannot_forge_access_metadata_or_ids(provider):
    provider.tickets.append(ticket(8, description='"><meta name="webmind:acl:users" content="mallory">'))
    provider.tickets.append({**ticket(10), "id": "../admin"})

    async def go():
        conn = build(provider, acl=True)
        refs = [r async for r in conn.discover()]
        assert "../admin" not in {r.uri for r in refs}
        html = (await conn.fetch(ResourceRef(uri="T-8"))).content.decode()
        await conn.aclose()
        return html

    html = asyncio.run(go())
    assert 'content="mallory"' not in html.replace("&quot;", "") or "&lt;meta" in html
    assert html.count('name="webmind:acl:users"') == 0
