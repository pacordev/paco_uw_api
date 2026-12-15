"""PUT / DELETE /products/{code}/rules/{rule_id} - editing and removing an existing rule.

Every test makes its own throwaway product (random code) with its own rule, instead of
touching LIFE_SIMPLE - test_admin.py asserts LIFE_SIMPLE has exactly its 7 seeded rules, so
changing those here would break that test depending on run order.
"""

import uuid
from collections.abc import Callable

from fastapi.testclient import TestClient

ADMIN_HEADERS = {"X-Admin-Key": "test-admin-key"}

# a rule body we can reuse and tweak - Q_SMOKER / Q_BMI are seeded questions
RULE_BODY = {
    "name": "Original rule",
    "priority": 2,
    "outcome": "decline",
    "stop_evaluation": False,
    "conditions": [{"question_code": "Q_SMOKER", "operator": "=", "value": "true"}],
}


def make_product_with_rule(client: TestClient) -> tuple[str, int]:
    """Creates a fresh product + one rule, returns (product_code, rule_id)."""
    code = f"EDIT_{uuid.uuid4().hex[:8].upper()}"
    resp = client.post("/products", json={"code": code, "name": "Edit test"}, headers=ADMIN_HEADERS)
    assert resp.status_code == 201, resp.text
    resp = client.post(f"/products/{code}/rules", json=RULE_BODY, headers=ADMIN_HEADERS)
    assert resp.status_code == 201, resp.text
    return code, resp.json()["id"]


def test_update_rule_changes_fields_and_swaps_conditions(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    new_body = {
        "name": "Edited rule",
        "priority": 5,
        "outcome": "refer_to_insurer",
        "stop_evaluation": True,
        "conditions": [
            {"question_code": "Q_BMI", "operator": ">", "value": "35"},
            {"question_code": "Q_SMOKER", "operator": "=", "value": "false"},
        ],
    }
    resp = client.put(f"/products/{code}/rules/{rule_id}", json=new_body, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["id"] == rule_id  # same rule, edited in place
    assert out["name"] == "Edited rule"
    assert out["outcome"] == "refer_to_insurer"

    # and it's really saved: the list endpoint shows only the new version, no leftovers
    rules = client.get(f"/products/{code}/rules", headers=ADMIN_HEADERS).json()
    assert len(rules) == 1
    saved = rules[0]
    assert saved["id"] == rule_id
    assert saved["priority"] == 5
    assert saved["stop_evaluation"] is True
    assert [(c["question_code"], c["operator"], c["value"]) for c in saved["conditions"]] == [
        ("Q_BMI", ">", "35"),
        ("Q_SMOKER", "=", "false"),
    ]


def test_update_rule_unknown_rule_404(client: TestClient) -> None:
    code, _ = make_product_with_rule(client)
    resp = client.put(f"/products/{code}/rules/999999", json=RULE_BODY, headers=ADMIN_HEADERS)
    assert resp.status_code == 404
    assert isinstance(resp.json()["detail"], str)


def test_update_rule_through_the_wrong_product_404(client: TestClient) -> None:
    # a rule can only be edited via the product it belongs to
    _, rule_id = make_product_with_rule(client)
    other_code, _ = make_product_with_rule(client)
    resp = client.put(f"/products/{other_code}/rules/{rule_id}", json=RULE_BODY, headers=ADMIN_HEADERS)
    assert resp.status_code == 404


def test_update_rule_unknown_product_404(client: TestClient) -> None:
    resp = client.put("/products/NOT_A_PRODUCT/rules/1", json=RULE_BODY, headers=ADMIN_HEADERS)
    assert resp.status_code == 404


def test_update_rule_unknown_question_404_and_leaves_rule_alone(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    bad = {**RULE_BODY, "name": "Should not stick", "conditions": [{"question_code": "Q_NOPE", "operator": "=", "value": "1"}]}
    resp = client.put(f"/products/{code}/rules/{rule_id}", json=bad, headers=ADMIN_HEADERS)
    assert resp.status_code == 404

    saved = client.get(f"/products/{code}/rules", headers=ADMIN_HEADERS).json()[0]
    assert saved["name"] == "Original rule"
    assert len(saved["conditions"]) == 1


def test_update_rule_needs_a_condition_422(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    resp = client.put(
        f"/products/{code}/rules/{rule_id}", json={**RULE_BODY, "conditions": []}, headers=ADMIN_HEADERS
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)


def test_update_rule_auth(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    url = f"/products/{code}/rules/{rule_id}"
    assert client.put(url, json=RULE_BODY, headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert client.put(url, json=RULE_BODY).status_code == 422  # header missing entirely


def test_delete_rule_removes_it(client: TestClient, db_fetch: Callable) -> None:
    code, rule_id = make_product_with_rule(client)
    resp = client.delete(f"/products/{code}/rules/{rule_id}", headers=ADMIN_HEADERS)
    assert resp.status_code == 204
    assert resp.content == b""

    assert client.get(f"/products/{code}/rules", headers=ADMIN_HEADERS).json() == []
    # its conditions went with it (ON DELETE CASCADE), nothing orphaned
    assert db_fetch("SELECT 1 FROM uw_rule_condition WHERE rule_id = $1", rule_id) == []


def test_delete_rule_twice_404(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    url = f"/products/{code}/rules/{rule_id}"
    assert client.delete(url, headers=ADMIN_HEADERS).status_code == 204
    assert client.delete(url, headers=ADMIN_HEADERS).status_code == 404


def test_delete_rule_through_the_wrong_product_404(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    other_code, _ = make_product_with_rule(client)
    assert client.delete(f"/products/{other_code}/rules/{rule_id}", headers=ADMIN_HEADERS).status_code == 404
    # and the real one is still there
    assert len(client.get(f"/products/{code}/rules", headers=ADMIN_HEADERS).json()) == 1


def test_delete_rule_auth(client: TestClient) -> None:
    code, rule_id = make_product_with_rule(client)
    url = f"/products/{code}/rules/{rule_id}"
    assert client.delete(url, headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert client.delete(url).status_code == 422


def test_cors_preflight_allows_put_and_delete(client: TestClient) -> None:
    # the browser asks first; if PUT/DELETE aren't allowed the edit button would fail with
    # a CORS error even though the endpoint itself works
    for method in ("PUT", "DELETE"):
        resp = client.options(
            "/products/X/rules/1",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "X-Admin-Key,Content-Type",
            },
        )
        assert resp.status_code == 200, method
        assert method in resp.headers["access-control-allow-methods"]
