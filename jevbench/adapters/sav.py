"""Adapter for Sav's native /v1/systemone interface.

Sav can be reached through an already-running HTTP server or loaded in-process
when the optional ``sav`` package is installed. Model aliases accept the public
names ``Sav-4B`` and ``Sav-0.8B`` and resolve to their Hugging Face repository
ids. Heavy imports are lazy so JevBench remains usable without ML dependencies.
"""

from __future__ import annotations

import importlib
import math
import os
import time
from typing import Any

from .base import DecisionResult, build_question, http_post_json

DEFAULT_MODEL = "sahenjp/Sav-4B"
MODEL_ALIASES = {
    "sav-4b": "sahenjp/Sav-4B",
    "sahenjp/sav-4b": "sahenjp/Sav-4B",
    "sav-0.8b": "sahenjp/Sav-0.8B",
    "sahenjp/sav-0.8b": "sahenjp/Sav-0.8B",
}


def resolve_model(model: str | None) -> str:
    """Resolve a public Sav alias to its canonical Hugging Face id."""
    if not model:
        return DEFAULT_MODEL
    return MODEL_ALIASES.get(str(model).lower(), str(model))


def _plain(value: Any) -> Any:
    """Convert pydantic/plain engine objects into JSON-safe Python values."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _plain(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(child) for child in value]
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric")
    result = float(value)
    if not math.isfinite(result) or not 0.0 <= result <= 1.0:
        raise ValueError(f"{name} out of range: {result}")
    return result


def exact_probs(probs: Any, labels: list) -> dict:
    """Validate and copy a probability map over exactly ``task.labels``.

    The values are not renormalized or otherwise repaired: native systems are
    scored on the distribution they actually returned.
    """
    if not isinstance(probs, dict):
        raise TypeError("answer probabilities must be a dict")
    want = set(labels)
    got = set(probs.keys())
    if got != want:
        raise ValueError(
            f"probability keys mismatch: missing={sorted(want - got)} extra={sorted(got - want)}"
        )
    return {label: _number(probs[label], f"probability[{label!r}]") for label in labels}


def answer_probs(answer: dict, qtype: str, labels: list) -> dict:
    """Map one typed Sav answer to JevBench's exact-label distribution."""
    if not isinstance(answer, dict):
        raise TypeError("answers.decision must be a dict")
    if answer.get("type") != qtype:
        raise ValueError("native answer type mismatch")
    if qtype == "noul":
        probs = answer.get("probabilities")
        if isinstance(probs, dict):
            return exact_probs(probs, labels)
        p_yes = _number(answer.get("noul"), "noul")
        return exact_probs({"no": 1.0 - p_yes, "yes": p_yes}, labels)
    return exact_probs(answer.get("probabilities"), labels)


class SavAdapter:
    """JevBench adapter for Sav-4B and Sav-0.8B."""

    name = "sav"
    cost_basis = "self_hosted_gpu"

    def __init__(
        self,
        endpoint=None,
        model=None,
        key_env="",
        timeout_s=120.0,
        price_input_per_m=None,
        price_output_per_m=None,
        revision=None,
        base_url=None,
        device="auto",
        dtype="auto",
        attention_mode="causal",
        load_in_4bit=False,
        engine=None,
    ):
        del key_env  # Sav's server is unauthenticated; never forward an unrelated key.
        self.endpoint = (
            base_url or endpoint or os.environ.get("SAV_BASE_URL") or os.environ.get("SAV_ENDPOINT") or ""
        ).rstrip("/")
        self.model = resolve_model(model or os.environ.get("SAV_MODEL"))
        self.timeout_s = timeout_s
        self.price_input_per_m = price_input_per_m
        self.price_output_per_m = price_output_per_m
        self.revision = revision
        self.device = device
        self.dtype = dtype
        self.attention_mode = attention_mode
        self.load_in_4bit = load_in_4bit
        self._engine = engine

    def build_request(self, task) -> dict:
        """Build the native typed request without labels, golds, or provenance."""
        question = build_question(task)
        if question["type"] in ("choice", "score") and question.get("criteria") is None:
            # Sav requires explicit options. Labels are already the public answer
            # contract, so using them as rubric-free option keys leaks no gold.
            question["criteria"] = (
                {str(label): None for label in task.labels}
                if question["type"] == "choice"
                else [str(label) for label in task.labels]
            )
        return {
            "state": task.state,
            "model": self.model,
            "questions": {"decision": question},
        }

    def load(self):
        """Load the optional in-process Torch engine once.

        HTTP mode has nothing to load. Local mode imports ``sav.engine`` only
        when first needed, keeping the benchmark's offline tests lightweight.
        """
        if self.endpoint:
            return None
        if self._engine is not None:
            return self._engine
        try:
            engine_pkg = importlib.import_module("sav.engine")
            engine_cls = getattr(engine_pkg, "TorchDecisionEngine", None)
            if engine_cls is None:
                engine_cls = importlib.import_module("sav.engine.torch_engine").TorchDecisionEngine
        except ImportError as exc:
            raise RuntimeError(
                "local sav mode requires the optional sav package; install sav or pass --endpoint"
            ) from exc
        self._engine = engine_cls(
            self.model,
            device=self.device,
            dtype=self.dtype,
            attention_mode=self.attention_mode,
            load_in_4bit=self.load_in_4bit,
        )
        return self._engine

    def _systemone_url(self) -> str:
        if self.endpoint.endswith("/v1/systemone"):
            return self.endpoint
        return f"{self.endpoint}/v1/systemone"

    def _run_http(self, body: dict, result: DecisionResult) -> dict:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "JevBench/1.2 (+https://github.com/fstandhartinger/jevbench)",
        }
        try:
            status, parsed, latency = http_post_json(
                self._systemone_url(), body, headers, self.timeout_s
            )
        except ConnectionError as exc:
            result.error = str(exc)
            return {}
        result.status = status
        result.latency_s = latency
        result.raw = parsed
        if status != 200 or not isinstance(parsed, dict):
            result.error = f"HTTP {status}: {str(parsed)[:300]}"
            return {}
        return parsed

    def _run_local(self, body: dict, result: DecisionResult) -> dict:
        started = time.perf_counter()
        try:
            schema = importlib.import_module("sav.schema")
            request = schema.SystemOneRequest(**body)
            response = self.load().decide(request)
            result.latency_s = time.perf_counter() - started
            return _plain(response)
        except Exception as exc:  # noqa: BLE001 - adapters report failures as DecisionResult
            result.latency_s = time.perf_counter() - started
            result.error = f"{type(exc).__name__}: {str(exc)[:300]}"
            return {}

    def run(self, task) -> DecisionResult:
        result = DecisionResult(
            adapter=self.name,
            ok=False,
            probs_source="native",
            model=self.model,
        )
        body = self.build_request(task)
        result.request_body = body
        parsed = self._run_http(body, result) if self.endpoint else self._run_local(body, result)
        if result.error or not parsed:
            if not result.error:
                result.error = "empty sav response"
            return result

        if self.endpoint:
            result.raw = parsed
        else:
            raw = dict(parsed)
            runtime = dict(raw.get("runtime") or {})
            runtime.setdefault("backend", getattr(self._engine, "backend", "sav-local"))
            runtime.setdefault("local_inprocess", True)
            if self.revision:
                runtime.setdefault("revision", self.revision)
            raw["runtime"] = runtime
            result.raw = raw
            parsed = raw

        answers = parsed.get("answers") or {}
        answer = answers.get("decision") if isinstance(answers, dict) else None
        try:
            result.probs = answer_probs(answer, task.question["type"], task.labels)
        except (TypeError, ValueError) as exc:
            result.error = f"answer parse failed: {exc}"
            return result
        usage = parsed.get("usage") or {}
        result.usage = usage if isinstance(usage, dict) else {}
        result.model = parsed.get("model") or self.model
        result.ok = True
        return result

    def reserve_estimate(self, task) -> float:
        return 0.0
