from __future__ import annotations

import pytest

from company_assistant.services.links import (
    LinkError,
    parse_direct_link_args,
    validate_and_normalize_url,
)
from tests.conftest import ALICE_ID, ALLOWED_CHAT_ID, make_actor


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "javascript:alert(1)",
        "ftp://files.example.com/a.zip",
        "file:///etc/passwd",
        "https://user:pass@example.com/secret",
        "https://user@example.com/secret",
        "https://localhost/admin",
        "https://not a url.com",
        "https://example.com/\x00bad",
        "https://example.com/" + ("a" * 2050),
        "https://example.com:99999/test",
    ],
)
def test_validate_url_rejects_unsafe_and_malformed(bad_url: str) -> None:
    with pytest.raises(LinkError):
        validate_and_normalize_url(bad_url)


def test_validate_url_preserves_signed_query_and_normalizes_scheme_host_only() -> None:
    orig = "HTTPS://Docs.Example.COM/Path/Case?Sig=AbC123==&Exp=99#Top"
    url, key, host = validate_and_normalize_url(orig)
    assert url == orig  # verbatim original preserved
    assert host == "docs.example.com"
    assert key == "https://docs.example.com/Path/Case?Sig=AbC123==&Exp=99#Top"


def test_parse_direct_link_args_single_url_rule() -> None:
    title, url = parse_direct_link_args("Grabbit Website https://grabbit.example.com")
    assert title == "Grabbit Website"
    assert url == "https://grabbit.example.com"

    title2, url2 = parse_direct_link_args("https://grabbit.example.com")
    assert title2 == ""
    assert url2 == "https://grabbit.example.com"

    with pytest.raises(LinkError, match="multiple URLs"):
        parse_direct_link_args("Two https://a.example.com https://b.example.com")


async def test_link_save_duplicate_delete_and_readd_without_network(
    services, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard against any accidental external HTTP fetch
    import httpx

    def _forbid_http(*args, **kwargs):
        raise AssertionError("LinkService must never fetch stored URLs over the network!")

    monkeypatch.setattr(httpx, "get", _forbid_http)
    monkeypatch.setattr(httpx, "AsyncClient", _forbid_http)

    alice = make_actor(ALICE_ID, display_name="Alice")

    # Default title to hostname when omitted
    lk1, created1 = await services.link_service.save_link(
        alice, title="", raw_url="https://Grabbit.Example.com/docs?v=1"
    )
    assert created1 is True
    assert lk1.title == "grabbit.example.com"

    # Duplicate active URL (different host casing) returns existing link ID without creating new row
    lk_dup, created_dup = await services.link_service.save_link(
        alice, title="Duplicate Title", raw_url="https://grabbit.example.com/docs?v=1"
    )
    assert created_dup is False
    assert lk_dup.id == lk1.id

    # Soft delete with confirmation, then re-add succeeds with a new ID
    _, pending = await services.link_service.request_delete(alice, lk1.id)
    deleted_id = await services.link_service.confirm_delete(alice, pending.token)
    assert deleted_id == lk1.id

    lk_readded, created_re = await services.link_service.save_link(
        alice, title="Grabbit Docs v2", raw_url="https://grabbit.example.com/docs?v=1"
    )
    assert created_re is True
    assert lk_readded.id != lk1.id
    assert lk_readded.title == "Grabbit Docs v2"

    page = await services.link_service.list_links(ALLOWED_CHAT_ID)
    assert [x.id for x in page.items] == [lk_readded.id]
