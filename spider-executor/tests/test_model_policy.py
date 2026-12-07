import mongomock
import pytest
from fastapi.testclient import TestClient

from spider_executor.api import create_app
from spider_executor.service import MongoControlService

POLICY = {
    "rules": [{"attempt": 1, "model": "qwen3-coder:free"}, {"attempt": 2, "model": "gpt-5.4"}],
    "split": [],
    "default_model": None,
    "budget_fallback_model": "deepseek-r1:free",
}


@pytest.fixture
def service():
    return MongoControlService(mongomock.MongoClient().spider)


@pytest.fixture
def client(service):
    return TestClient(create_app(service))


def test_no_policy_reads_as_empty(service) -> None:
    assert service.model_policy() == {
        "rules": [],
        "split": [],
        "default_model": None,
        "budget_fallback_model": None,
        "updated_at": None,
    }


def test_policy_is_stored_where_the_doctor_reads_it(service) -> None:
    service.set_model_policy(POLICY)

    document = service.db.runtime_state.find_one({"_id": "model_policy"})
    assert document["rules"] == POLICY["rules"]
    assert document["budget_fallback_model"] == "deepseek-r1:free"
    assert document["updated_at"] is not None
    assert service.model_policy()["rules"] == POLICY["rules"]


def test_saving_replaces_the_whole_policy(service) -> None:
    service.set_model_policy(POLICY)

    service.set_model_policy({"default_model": "gpt-5.4"})

    stored = service.model_policy()
    assert stored["rules"] == []
    assert stored["budget_fallback_model"] is None
    assert stored["default_model"] == "gpt-5.4"


def test_clearing_returns_to_the_doctor_default(service) -> None:
    service.set_model_policy(POLICY)

    service.clear_model_policy()

    assert service.db.runtime_state.find_one({"_id": "model_policy"}) is None


def test_rules_are_stored_sorted_by_attempt(service) -> None:
    service.set_model_policy(
        {"rules": [{"attempt": 3, "model": "c"}, {"attempt": 1, "model": "a"}]}
    )

    assert [rule["attempt"] for rule in service.model_policy()["rules"]] == [1, 3]


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ({"rules": [{"attempt": 0, "model": "a"}]}, "attempt"),
        ({"rules": [{"attempt": 1, "model": "a"}, {"attempt": 1, "model": "b"}]}, "twice"),
        ({"split": [{"model": "a", "weight": 0}]}, "weight"),
        ({"split": [{"model": "a", "weight": 1}, {"model": "a", "weight": 2}]}, "twice"),
        ({"default_model": "has space"}, "model"),
        ({"rules": [{"attempt": 1, "model": ""}]}, "model"),
    ],
)
def test_invalid_policies_are_rejected(client, policy, message) -> None:
    response = client.put("/api/v1/model-policy", json=policy)

    assert response.status_code == 422
    assert message in response.text


def test_api_round_trip(client) -> None:
    assert client.get("/api/v1/model-policy").json()["rules"] == []

    saved = client.put("/api/v1/model-policy", json=POLICY)

    assert saved.status_code == 200
    assert saved.json()["rules"] == POLICY["rules"]
    assert client.get("/api/v1/model-policy").json()["budget_fallback_model"] == "deepseek-r1:free"
    assert client.delete("/api/v1/model-policy").status_code == 200
    assert client.get("/api/v1/model-policy").json()["budget_fallback_model"] is None


def test_api_rejects_unknown_fields(client) -> None:
    assert client.put("/api/v1/model-policy", json={"rulez": []}).status_code == 422
