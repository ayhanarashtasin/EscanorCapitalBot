from __future__ import annotations

import pytest

from company_assistant.services.search import SearchError
from tests.conftest import ALICE_ID, ALLOWED_CHAT_ID, make_actor


async def test_search_case_insensitive_unicode_like_escaping_and_pagination(services) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice")

    t1, _ = await services.task_service.create_task(alice, "Grabbit 100% landing_page launch")
    t2, _ = await services.task_service.create_task(alice, "Completed Grabbit audit")
    await services.task_service.complete_task(alice, t2.id)
    t3, _ = await services.task_service.create_task(alice, "গ্র্যাবিট বাংলা টাস্ক")
    t_del, _ = await services.task_service.create_task(alice, "Deleted Grabbit draft")
    _, del_tok = await services.task_service.request_delete(alice, t_del.id)
    await services.task_service.confirm_delete(alice, del_tok.token)

    lk1, _ = await services.link_service.save_link(
        alice, title="Grabbit Staging", raw_url="https://staging.grabbit.example.com"
    )
    lk2, _ = await services.link_service.save_link(
        alice, title="Design Figma", raw_url="https://figma.example.com/grabbit-ui"
    )

    # Case-insensitive search finds open + completed tasks and matching links, excludes deleted
    res = await services.search_service.search(ALLOWED_CHAT_ID, "grabbit", page=1)
    assert res.total == 4
    assert [(i.kind, i.id) for i in res.items] == [
        ("task", t1.id),
        ("task", t2.id),
        ("link", lk1.id),
        ("link", lk2.id),
    ]

    # Literal LIKE metacharacters (%) and (_) must NOT act as wildcards
    res_pct = await services.search_service.search(ALLOWED_CHAT_ID, "100%")
    assert [(i.kind, i.id) for i in res_pct.items] == [("task", t1.id)]

    res_under = await services.search_service.search(ALLOWED_CHAT_ID, "landing_page")
    assert [(i.kind, i.id) for i in res_under.items] == [("task", t1.id)]

    res_only_pct = await services.search_service.search(ALLOWED_CHAT_ID, "%")
    assert [(i.kind, i.id) for i in res_only_pct.items] == [("task", t1.id)]

    # SQL-injection-looking query is treated safely as literal search
    res_sqli = await services.search_service.search(ALLOWED_CHAT_ID, "'; DROP TABLE tasks; --")
    assert res_sqli.total == 0

    # Bangla / Unicode substring search works
    res_bn = await services.search_service.search(ALLOWED_CHAT_ID, "গ্র্যাবিট")
    assert [(i.kind, i.id) for i in res_bn.items] == [("task", t3.id)]

    # Empty / oversized / invalid page rejected
    with pytest.raises(SearchError):
        await services.search_service.search(ALLOWED_CHAT_ID, "   ")
    with pytest.raises(SearchError):
        await services.search_service.search(ALLOWED_CHAT_ID, "a" * 101)
    with pytest.raises(SearchError):
        await services.search_service.search(ALLOWED_CHAT_ID, "grabbit", page=0)
