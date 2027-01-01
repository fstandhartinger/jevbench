import json
import math
import sys
from types import ModuleType
from unittest.mock import patch

import pytest
from jevbench.adapters import SavAdapter
from jevbench.adapters.sav import DEFAULT_MODEL, resolve_model
from jevbench.tasks import Task


def task(kind="choice", criteria=None, labels=None):
    if criteria is None:
        criteria = {"a": "Alpha", "b": "Beta"} if kind == "choice" else None
    if labels is None:
        labels = {"noul": ["no", "yes"], "score": ["0", "1", "2"]}.get(kind, ["a", "b"])
    return Task(
        id="private-id-must-not-leak",
        family="f",
        state={"text": "Evidence"},
        question={"type": kind, "instructions": "Decide this.", "criteria": criteria},
        labels=labels,
        expected=None,
        split="private",
        provenance={"rationale": "rationale-must-not-leak"},
    )


def response(kind, probabilities):
    answer = {"type": kind, "probabilities": probabilities}
    if kind == "noul":
        answer["noul"] = probabilities["yes"]
    elif kind == "choice":
        answer["choice"] = max(probabilities, key=probabilities.get)
        answer["confidence"] = max(probabilities.values())
    else:
        answer["score"] = sum(float(k) * v for k, v in probabilities.items())
        answer["values"] = {k: float(k) for k in probabilities}
        answer["confidence"] = max(probabilities.values())
    return {
        "model": "sav-test",
        "answers": {"decision": answer},
        "usage": {"input_tokens": 42, "questions": 1, "latency_ms": 12.0},
    }


@pytest.mark.parametrize(
    "kind,criteria,labels,probabilities",
    [
        ("choice", {"a": "Alpha", "b": "Beta"}, ["a", "b"], {"a": 0.25, "b": 0.75}),
        ("noul", {"true": "Yes rubric", "false": "No rubric"}, ["no", "yes"], {"no": 0.2, "yes": 0.8}),
        ("score", ["low", "middle", "high"], ["0", "1", "2"], {"0": 0.1, "1": 0.3, "2": 0.6}),
    ],
)
def test_http_choice_noul_score_exact_normalized_probs(kind, criteria, labels, probabilities):
    payload = response(kind, probabilities)
    with patch("jevbench.adapters.sav.http_post_json", return_value=(200, payload, 0.12)) as post:
        result = SavAdapter(endpoint="http://sav.example").run(task(kind, criteria, labels))
    assert result.ok is True
    assert result.probs == probabilities
    assert set(result.probs) == set(labels)
    assert math.isclose(sum(result.probs.values()), 1.0)
    assert result.latency_s == 0.12
    assert result.usage["input_tokens"] == 42
    sent = post.call_args.args[1]
    assert sent["model"] == DEFAULT_MODEL
    assert "must-not-leak" not in json.dumps(sent)
    assert "expected" not in json.dumps(sent)


def test_noul_scalar_fallback_and_model_aliases():
    assert resolve_model("Sav-4B") == "sahenjp/Sav-4B"
    assert resolve_model("sav-0.8b") == "sahenjp/Sav-0.8B"
    payload = response("noul", {"no": 0.25, "yes": 0.75})
    del payload["answers"]["decision"]["probabilities"]
    with patch("jevbench.adapters.sav.http_post_json", return_value=(200, payload, 0.1)):
        result = SavAdapter(endpoint="http://sav.example", model="Sav-0.8B").run(
            task("noul", {"true": "Yes", "false": "No"}, ["no", "yes"])
        )
    assert result.ok is True
    assert result.probs == {"no": 0.25, "yes": 0.75}
    assert math.isclose(sum(result.probs.values()), 1.0)


def test_wrong_probability_keys_fail_closed():
    payload = response("choice", {"a": 0.5, "c": 0.5})
    with patch("jevbench.adapters.sav.http_post_json", return_value=(200, payload, 0.1)):
        result = SavAdapter(endpoint="http://sav.example").run(task())
    assert result.ok is False
    assert "keys mismatch" in result.error


def test_local_inprocess_engine_without_network_or_ml_imports(monkeypatch):
    class FakeRequest:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeEngine:
        backend = "fake"
        model_name_or_path = "fake-sav"

        def __init__(self):
            self.requests = []

        def decide(self, request):
            self.requests.append(request)
            return response("choice", {"a": 0.4, "b": 0.6})

    sav_module = ModuleType("sav")
    sav_module.__path__ = []
    schema_module = ModuleType("sav.schema")
    schema_module.SystemOneRequest = FakeRequest
    monkeypatch.setitem(sys.modules, "sav", sav_module)
    monkeypatch.setitem(sys.modules, "sav.schema", schema_module)

    engine = FakeEngine()
    result = SavAdapter(engine=engine).run(task())
    assert result.ok is True
    assert result.probs == {"a": 0.4, "b": 0.6}
    assert math.isclose(sum(result.probs.values()), 1.0)
    assert engine.requests[0].kwargs["model"] == DEFAULT_MODEL
    assert engine.requests[0].kwargs["questions"]["decision"]["type"] == "choice"
    assert result.raw["runtime"]["local_inprocess"] is True


def test_local_load_imports_torch_engine_lazily(monkeypatch):
    created = {}

    class FakeTorchEngine:
        def __init__(self, model, **kwargs):
            created["model"] = model
            created["kwargs"] = kwargs

    sav_module = ModuleType("sav")
    sav_module.__path__ = []
    engine_module = ModuleType("sav.engine")
    torch_module = ModuleType("sav.engine.torch_engine")
    torch_module.TorchDecisionEngine = FakeTorchEngine
    sav_module.engine = engine_module
    engine_module.torch_engine = torch_module
    monkeypatch.setitem(sys.modules, "sav", sav_module)
    monkeypatch.setitem(sys.modules, "sav.engine", engine_module)
    monkeypatch.setitem(sys.modules, "sav.engine.torch_engine", torch_module)

    adapter = SavAdapter(model="Sav-0.8B")
    assert created == {}
    assert adapter.load() is not None
    assert created["model"] == "sahenjp/Sav-0.8B"
    assert created["kwargs"]["device"] == "auto"
    assert created["kwargs"]["dtype"] == "auto"


def test_rubric_free_choice_uses_labels_as_option_keys_and_endpoint_is_not_doubled():
    t = task()
    t.question["criteria"] = None
    row = SavAdapter().build_request(t)
    assert row["questions"]["decision"]["criteria"] == {"a": None, "b": None}
    adapter = SavAdapter(base_url="http://sav.example/v1/systemone")
    assert adapter._systemone_url() == "http://sav.example/v1/systemone"
