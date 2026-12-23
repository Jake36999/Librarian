"""HTTP integration coverage for the bounded folder review endpoint."""

from resource_librarian.staging import StagingStore
from test_app import served  # noqa: F401


def _folder(item_id, status="waiting"):
    return {
        "id": item_id,
        "kind": "folder",
        "path": item_id,
        "name": item_id,
        "status": status,
        "decision": {"purpose": "own-current"} if status == "accepted" else None,
        "inventory_metadata": [],
    }


def test_folder_page_http_person_paging_filter_stale_and_legacy(served):
    app, client, _ = served
    store = StagingStore(app.vault)
    for item_id in ("alpha", "bravo", "charlie", "delta", "echo"):
        store.add(_folder(item_id, "accepted" if item_id == "echo" else "waiting"))

    status, first = client.get("/api/folders/page?status=waiting&limit=2")
    assert status == 200
    assert first["counts"] == {"total": 5, "waiting": 4, "accepted": 1}
    assert first["population_id"] and first["next_cursor"]
    assert [card["id"] for card in first["cards"]] == ["alpha", "bravo"]

    status, second = client.get(
        "/api/folders/page?status=waiting&limit=2&cursor=" + first["next_cursor"]
    )
    assert status == 200
    assert [card["id"] for card in second["cards"]] == ["charlie", "delta"]
    assert second["next_cursor"] == ""

    status, accepted = client.get("/api/folders/page?status=accepted&limit=2")
    assert status == 200
    assert [card["id"] for card in accepted["cards"]] == ["echo"]
    assert accepted["counts"] == first["counts"]

    # Any population change makes an outstanding continuation unusable.
    status, pending = client.get("/api/folders/page?status=waiting&limit=2")
    assert status == 200 and pending["next_cursor"]
    store.add(_folder("foxtrot"))
    status, stale = client.get(
        "/api/folders/page?status=waiting&limit=2&cursor=" + pending["next_cursor"]
    )
    assert status == 409
    assert "FOLDER_PAGE_STALE" in stale["error"]

    status, invalid = client.get("/api/folders/page?status=unknown&limit=2")
    assert status == 400
    assert "FOLDER_PAGE_CURSOR" in invalid["error"]

    # The unpaged compatibility route continues to return every card.
    status, legacy = client.get("/api/folders")
    assert status == 200
    assert {card["id"] for card in legacy["cards"]} == {
        "alpha", "bravo", "charlie", "delta", "echo", "foxtrot"
    }


def test_folder_page_http_rejects_out_of_range_limit(served):
    _, client, _ = served
    status, body = client.get("/api/folders/page?status=waiting&limit=0")
    assert status == 400
    assert "FOLDER_PAGE_CURSOR" in body["error"]
