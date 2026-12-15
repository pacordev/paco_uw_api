"""Sequential question flow (sql/phase9_sequential_flow.sql) - a product with
flow_mode='sequential' only unlocks the next question when the previous answer matches its
expected_answer, and a failed gate ends the quote with that question's on_fail_outcome.

Builds its own throwaway product through the admin endpoints, so the seed data (all
'all_at_once') stays untouched and doubles as the "old behavior didn't change" check.
"""

from typing import Callable

import pytest
from fastapi.testclient import TestClient

ADMIN_HEADERS = {"X-Admin-Key": "test-admin-key"}
PRODUCT = "SEQ_TEST"


@pytest.fixture(scope="module", autouse=True)
def sequential_product(client: TestClient) -> None:
    # A: must answer false to move on (default on_fail = decline)
    # B: no expected_answer, so it never gates
    # C: must answer "ok", fails to refer_to_insurer instead of the default
    resp = client.post(
        "/products",
        json={"code": PRODUCT, "name": "Sequential test", "flow_mode": "sequential"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["flow_mode"] == "sequential"

    questions = [
        {"question_code": "Q_SEQ_A", "text": "Smoker?", "answer_type": "boolean",
         "sequence": 1, "expected_answer": "false"},
        {"question_code": "Q_SEQ_B", "text": "Age?", "answer_type": "number", "sequence": 2},
        {"question_code": "Q_SEQ_C", "text": "Say ok", "answer_type": "text", "sequence": 3,
         "expected_answer": "ok", "on_fail_outcome": "refer_to_insurer"},
    ]
    for q in questions:
        resp = client.post(f"/products/{PRODUCT}/questions", json=q, headers=ADMIN_HEADERS)
        assert resp.status_code == 201, resp.text


def _answer(client: TestClient, quote_id: int, token: str, code: str, text: str):
    return client.post(
        f"/quotes/{quote_id}/answers",
        json={"answers": [{"question_code": code, "answer_text": text}]},
        headers={"X-Quote-Token": token},
    )


def test_flow_mode_shows_up_on_products(client: TestClient) -> None:
    products = {p["code"]: p for p in client.get("/products").json()}
    assert products[PRODUCT]["flow_mode"] == "sequential"
    assert products["LIFE_SIMPLE"]["flow_mode"] == "all_at_once"


def test_invalid_flow_mode_rejected(client: TestClient) -> None:
    resp = client.post(
        "/products",
        json={"code": "BAD_FLOW", "name": "x", "flow_mode": "whenever"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 422


def test_sequential_product_only_lists_first_question(client: TestClient) -> None:
    questions = client.get(f"/products/{PRODUCT}/questions").json()
    assert [q["question_code"] for q in questions] == ["Q_SEQ_A"]
    # the answer key stays private
    assert "expected_answer" not in questions[0]


def test_admin_key_unlocks_the_full_question_list(client: TestClient) -> None:
    resp = client.get(f"/products/{PRODUCT}/questions", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert [q["question_code"] for q in resp.json()] == ["Q_SEQ_A", "Q_SEQ_B", "Q_SEQ_C"]

    # admins also get the gate settings, applicants never do (checked above and below)
    gates = {q["question_code"]: (q["expected_answer"], q["on_fail_outcome"]) for q in resp.json()}
    assert gates == {
        "Q_SEQ_A": ("false", "decline"),
        "Q_SEQ_B": (None, "decline"),
        "Q_SEQ_C": ("ok", "refer_to_insurer"),
    }
    public = client.get("/products/LIFE_SIMPLE/questions").json()
    assert all("expected_answer" not in q and "on_fail_outcome" not in q for q in public)

    # a wrong key is an error, not a silent fallback to the applicant view
    resp = client.get(f"/products/{PRODUCT}/questions", headers={"X-Admin-Key": "nope"})
    assert resp.status_code == 401


def test_happy_path_walks_every_question(
    client: TestClient, create_quote: Callable[[str], tuple[int, str]]
) -> None:
    quote_id, token = create_quote(PRODUCT)

    body = _answer(client, quote_id, token, "Q_SEQ_A", "false").json()
    assert body["status"] == "in_progress"
    assert body["next_question"]["question_code"] == "Q_SEQ_B"
    assert "expected_answer" not in body["next_question"]

    body = _answer(client, quote_id, token, "Q_SEQ_B", "40").json()
    assert body["status"] == "in_progress"
    assert body["next_question"]["question_code"] == "Q_SEQ_C"

    body = _answer(client, quote_id, token, "Q_SEQ_C", "OK").json()  # case shouldn't matter
    assert body["status"] == "complete"
    assert body["next_question"] is None
    assert body["outcome"] is None

    # finished flow evaluates through the normal rules engine like any other quote
    resp = client.post(
        f"/quotes/{quote_id}/evaluate", json={"strategy": "full"}, headers={"X-Quote-Token": token}
    )
    assert resp.status_code == 200
    assert resp.json()["strategy"] == "full"


def test_answering_out_of_order_is_409_and_saves_nothing(
    client: TestClient,
    create_quote: Callable[[str], tuple[int, str]],
    db_fetch: Callable[..., list],
) -> None:
    quote_id, token = create_quote(PRODUCT)

    resp = _answer(client, quote_id, token, "Q_SEQ_B", "40")
    assert resp.status_code == 409
    assert isinstance(resp.json()["detail"], str)
    assert db_fetch("SELECT 1 FROM quote_answer WHERE quote_id = $1", quote_id) == []


def test_cant_go_back_and_change_an_answer(
    client: TestClient, create_quote: Callable[[str], tuple[int, str]]
) -> None:
    quote_id, token = create_quote(PRODUCT)
    assert _answer(client, quote_id, token, "Q_SEQ_A", "false").status_code == 200

    # A is already answered, so it's no longer the "next" question
    assert _answer(client, quote_id, token, "Q_SEQ_A", "true").status_code == 409


def test_failed_gate_stops_the_flow_with_on_fail_outcome(
    client: TestClient,
    create_quote: Callable[[str], tuple[int, str]],
    db_fetch: Callable[..., list],
) -> None:
    quote_id, token = create_quote(PRODUCT)

    body = _answer(client, quote_id, token, "Q_SEQ_A", "true").json()
    assert body["status"] == "stopped"
    assert body["outcome"] == "decline"
    assert body["next_question"] is None

    # nothing else unlocks after a stop
    assert _answer(client, quote_id, token, "Q_SEQ_B", "40").status_code == 409

    # evaluate hands back the recorded gate decision, whatever strategy was asked for
    resp = client.post(
        f"/quotes/{quote_id}/evaluate",
        json={"strategy": "short_circuit"},
        headers={"X-Quote-Token": token},
    )
    assert resp.status_code == 200
    out = resp.json()
    assert out["strategy"] == "gate"
    assert out["outcome"] == "decline"
    assert out["trigger"] == {
        "rule_name": "Gate on Q_SEQ_A",
        "question_codes": ["Q_SEQ_A"],
        "stopped_early": True,
    }

    # one gate row total - evaluating again must not pile up duplicates
    rows = db_fetch(
        "SELECT 1 FROM quote_evaluation WHERE quote_id = $1 AND strategy = 'gate'", quote_id
    )
    assert len(rows) == 1


def test_each_question_has_its_own_on_fail_outcome(
    client: TestClient, create_quote: Callable[[str], tuple[int, str]]
) -> None:
    quote_id, token = create_quote(PRODUCT)
    _answer(client, quote_id, token, "Q_SEQ_A", "false")
    _answer(client, quote_id, token, "Q_SEQ_B", "40")

    body = _answer(client, quote_id, token, "Q_SEQ_C", "nope").json()
    assert body["status"] == "stopped"
    assert body["outcome"] == "refer_to_insurer"


def test_all_at_once_products_are_unchanged(
    client: TestClient, create_quote: Callable[[str], tuple[int, str]]
) -> None:
    quote_id, token = create_quote("LIFE_SIMPLE")
    resp = _answer(client, quote_id, token, "Q_SMOKER", "true")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] is None
    assert body["next_question"] is None
    assert body["outcome"] is None


def test_parallel_submissions_for_the_same_question_cant_both_win(
    client: TestClient,
    create_quote: Callable[[str], tuple[int, str]],
    db_fetch: Callable[..., list],
) -> None:
    # two requests race to answer question A (one passes the gate, one fails it). The quote
    # is locked per submission, so exactly one gets in and the other sees A as already
    # answered (409) - the loser can't overwrite the winner's answer.
    from concurrent.futures import ThreadPoolExecutor

    for _ in range(5):  # a race is hit-or-miss, so try a few quotes
        quote_id, token = create_quote(PRODUCT)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(_answer, client, quote_id, token, "Q_SEQ_A", value)
                for value in ("false", "true")
            ]
            statuses = sorted(f.result().status_code for f in futures)
        assert statuses == [200, 409]

        rows = db_fetch(
            "SELECT 1 FROM quote_answer qa JOIN uw_question q ON q.id = qa.question_id "
            "WHERE qa.quote_id = $1 AND q.code = 'Q_SEQ_A'",
            quote_id,
        )
        assert len(rows) == 1
