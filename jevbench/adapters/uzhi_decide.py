"""Adapter for the Uzhi-Decide open-weights decision model family (Uzhi-Decide-4B / 9B).

Runs against an unmodified stock vLLM server (``POST {endpoint}/v1/completions``)
serving ``Uzhi-AI/Uzhi-Decide-4B`` (or ``Uzhi-AI/Uzhi-Decide-9B``) locally on the
evaluator's own GPU, with zero custom server plugins and zero external Python
dependencies beyond the standard library.

Each task is mapped to a single forward pass (``max_tokens=1, temperature=0.0``)
over Uzhi-Decide's fixed decision template (including its 8 trained Qwen3.5
prefill-native latent thought registers) and 256 verified single-token uppercase
option anchors (``A..Z, AA..JU``). The returned distribution is the model's own
conditional softmax over the declared option anchors at temperature 1.0 by
default (``probs_source="native"``). No prose is generated, no task IDs/family
tags/expected answers/provenance are sent, and no truncation, retries, or
distribution repair are performed.

An optional ``mode="systemone"`` (via ``--request-options '{"mode": "systemone"}'``)
is also supported for TypeSafe-compatible ``POST {endpoint}/v1/systemone`` servers.
See ``docs/uzhi-decide.md`` for pinned checkpoint hashes and reproducible serving.
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

from .base import DecisionResult, http_post_json

# 256 verified single-token uppercase anchors for the Qwen3.5 BPE vocabulary.
OPTION_ANCHORS: tuple[str, ...] = (
    "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M",
    "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z",
    "AA", "AB", "AC", "AD", "AE", "AF", "AG", "AH", "AI", "AJ", "AK", "AL", "AM",
    "AN", "AO", "AP", "AQ", "AR", "AS", "AT", "AU", "AV", "AW", "AX", "AY", "AZ",
    "BA", "BB", "BC", "BD", "BE", "BF", "BG", "BH", "BI", "BJ", "BK", "BL", "BM",
    "BN", "BO", "BP", "BR", "BS", "BT", "BU", "BV", "BW", "BX", "BY",
    "CA", "CB", "CC", "CD", "CE", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CP", "CR", "CS", "CT", "CU", "CV", "CW", "CX", "CY",
    "DA", "DB", "DC", "DD", "DE", "DF", "DG", "DH", "DI", "DJ", "DK", "DL", "DM",
    "DN", "DO", "DP", "DR", "DS", "DT", "DU", "DV", "DW", "DX", "DY",
    "EA", "EB", "EC", "ED", "EE", "EF", "EG", "EH", "EI", "EK", "EL", "EM", "EN",
    "EO", "EP", "EQ", "ER", "ES", "ET", "EU", "EV", "EW", "EX", "EZ",
    "FA", "FB", "FC", "FD", "FE", "FF", "FG", "FH", "FI", "FK", "FL", "FM", "FN",
    "FO", "FP", "FR", "FS", "FT", "FU", "FW", "FX", "FY",
    "GA", "GB", "GC", "GD", "GE", "GF", "GG", "GH", "GI", "GL", "GM", "GN", "GO",
    "GP", "GR", "GS", "GT", "GU", "GV", "GW", "GX", "GY",
    "HA", "HB", "HC", "HD", "HE", "HF", "HG", "HH", "HI", "HK", "HL", "HM", "HN",
    "HO", "HP", "HQ", "HR", "HS", "HT", "HU", "HV", "HW", "HX", "HY", "HZ",
    "IA", "IB", "IC", "ID", "IE", "IF", "IG", "IH", "II", "IJ", "IK", "IL", "IM",
    "IN", "IO", "IP", "IQ", "IR", "IS", "IT", "IU", "IV", "IW", "IX", "IZ",
    "JA", "JB", "JC", "JD", "JE", "JI", "JJ", "JK", "JM", "JO", "JP", "JR", "JS",
    "JT", "JU",
)

# 8 native Qwen3.5 special tokens trained as prefill-native latent thought registers
# (token IDs 248060..248065, 248072..248073).
LATENT_REG_TOKENS = (
    "<|fim_prefix|><|fim_middle|><|fim_suffix|><|fim_pad|>"
    "<|repo_name|><|file_sep|><tts_pad><tts_text_bos>"
)

SYSTEMONE_SYS = (
    "You are a calibrated System-1 decision model. "
    "Read the provided state, question, and candidate options carefully, then select the single best option label. "
    "Output ONLY the exact option label (e.g., A, B, or AA) with no explanation, punctuation, or extra tokens."
)

SCORE_SYS = (
    "You are a calibrated System-1 ordinal scoring model. "
    "Read the provided state, scoring rubric, and ordered score levels carefully, then select the single best level label. "
    "Output ONLY the exact option label (e.g., A, B, C, ...) with no explanation, punctuation, or extra tokens."
)


def _format_desc(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _render_state(state: Any) -> str:
    if state is None or state == "" or state == {} or state == []:
        return ""
    if isinstance(state, str):
        text = state.strip()
        return f"State:\n{text}\n\n" if text else ""
    return f"State:\n{json.dumps(state, ensure_ascii=False, sort_keys=True)}\n\n"


def _build_option_entries(task: Any) -> tuple[list[str], list[str]]:
    """Build ordered (labels, rendered_descriptions) matching exact ``task.labels``."""
    qtype = str(task.question["type"]).strip().lower()
    criteria = task.question.get("criteria")
    labels = [str(label) for label in task.labels]

    if qtype == "noul":
        cdict = criteria if isinstance(criteria, dict) else {}
        descs: list[str] = []
        for lab in labels:
            desc = _format_desc(cdict.get("true" if lab == "yes" else "false"))
            tag = "Yes" if lab == "yes" else "No"
            descs.append(f"{tag} — {desc}" if desc else tag)
        return labels, descs

    if qtype == "score":
        descs = []
        for idx, lab in enumerate(labels):
            raw_desc = None
            if isinstance(criteria, list) and idx < len(criteria):
                raw_desc = criteria[idx]
            elif isinstance(criteria, dict) and lab in criteria:
                raw_desc = criteria[lab]
            desc = _format_desc(raw_desc)
            descs.append(f"Score {lab}: {desc}" if desc else f"Score {lab}")
        return labels, descs

    if qtype == "choice":
        cdict = criteria if isinstance(criteria, dict) else {}
        descs = []
        for lab in labels:
            desc = _format_desc(cdict.get(lab))
            descs.append(f"{lab}: {desc}" if (desc and desc != lab) else lab)
        return labels, descs

    raise ValueError(f"unsupported task question type: {qtype!r}")


def _validate_positive_temperature(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"temperature must be a positive finite number, got {value!r}")
    temp = float(value)
    if not math.isfinite(temp) or temp <= 0.0:
        raise ValueError(f"temperature must be a positive finite number, got {value!r}")
    return temp


def _load_calibration(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"calibration file not found: {path}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError("calibration JSON root must be an object")
    return data


def _resolve_temperature(calibration: dict[str, Any], qtype: str, n_options: int, fallback: float) -> float:
    if not calibration:
        return fallback
    temps = calibration.get("temperatures")
    if isinstance(temps, dict):
        ctype = {"noul": "boolean", "choice": "choice", "score": "ordinal"}.get(qtype, "choice")
        if n_options <= 2:
            bucket = "2"
        elif n_options <= 5:
            bucket = "3-5"
        elif n_options <= 10:
            bucket = "6-10"
        elif n_options <= 25:
            bucket = "11-25"
        else:
            bucket = "26-254"
        key = f"{ctype}:{bucket}"
        if key in temps:
            return _validate_positive_temperature(temps[key])
    by_type = calibration.get("temperature_by_type_default") or calibration.get("temperature_by_type")
    if isinstance(by_type, dict) and qtype in by_type:
        return _validate_positive_temperature(by_type[qtype])
    if "temperature" in calibration:
        return _validate_positive_temperature(calibration["temperature"])
    return fallback


class UzhiDecideAdapter:
    """Official JevBench adapter for ``Uzhi-AI/Uzhi-Decide-4B`` and ``Uzhi-AI/Uzhi-Decide-9B``."""

    name = "uzhi_decide"
    cost_basis = "self_hosted_gpu"

    def __init__(
        self,
        endpoint: str | None = None,
        model: str | None = None,
        key_env: str = "",
        timeout_s: float = 120.0,
        price_input_per_m: float | None = None,
        price_output_per_m: float | None = None,
        *,
        mode: str = "vllm_direct",
        latent_registers: bool = True,
        temperature: float = 1.0,
        max_logprobs: int = 256,
        calibration_path: str | None = None,
    ) -> None:
        self.endpoint = (endpoint or "http://127.0.0.1:8000").rstrip("/")
        self.model = model or "Uzhi-AI/Uzhi-Decide-4B"
        self.key_env = key_env
        self.timeout_s = float(timeout_s)
        self.price_input_per_m = price_input_per_m
        self.price_output_per_m = price_output_per_m
        self.mode = str(mode).strip().lower()
        self.latent_registers = bool(latent_registers)
        self.temperature = _validate_positive_temperature(temperature)
        self.max_logprobs = int(max_logprobs)
        self.calibration_path = calibration_path
        self.request_options: dict[str, Any] = {}
        self._calibration_cache: dict[str, dict[str, Any]] = {}

    def _opt(self, key: str, default: Any) -> Any:
        opts = self.request_options if isinstance(self.request_options, dict) else {}
        return opts.get(key, default)

    def _get_calibration(self) -> dict[str, Any]:
        cpath = self._opt("calibration_path", self.calibration_path)
        if not cpath:
            return {}
        key = str(cpath)
        if key not in self._calibration_cache:
            self._calibration_cache[key] = _load_calibration(cpath)
        return self._calibration_cache[key]

    def _auth_headers(self) -> tuple[dict[str, str] | None, str | None]:
        headers = {"Content-Type": "application/json"}
        if self.key_env:
            key = os.environ.get(self.key_env, "")
            if not key:
                return None, f"Missing key environment variable: {self.key_env}"
            headers["Authorization"] = f"Bearer {key}"
        return headers, None

    @staticmethod
    def build_prompt(task: Any, *, latent_registers: bool = True) -> tuple[str, list[str], list[str]]:
        """Render the fixed Uzhi-Decide single-pass prompt without task metadata or gold answers."""
        qtype = str(task.question["type"]).strip().lower()
        labels, descs = _build_option_entries(task)
        if not 2 <= len(labels) <= len(OPTION_ANCHORS):
            raise ValueError(
                f"Uzhi-Decide supports 2-{len(OPTION_ANCHORS)} options; got {len(labels)} (no truncation)"
            )
        anchors = list(OPTION_ANCHORS[: len(labels)])
        options_block = "\n".join(f"{anc}. {desc}" for anc, desc in zip(anchors, descs))
        instructions = str(task.question.get("instructions") or "").strip()

        if qtype == "noul":
            sys_prompt = SYSTEMONE_SYS
            q_tag = "yesno"
            ending = "Answer (A or B):" if len(anchors) == 2 else f"Answer ({anchors[0]}..{anchors[-1]}):"
        elif qtype == "score":
            sys_prompt = SCORE_SYS
            q_tag = "score"
            ending = f"Answer ({anchors[0]}..{anchors[-1]}):"
        else:
            sys_prompt = SYSTEMONE_SYS
            q_tag = "choice"
            ending = f"Answer ({anchors[0]}..{anchors[-1]}):"

        user_content = (
            f"{_render_state(task.state)}"
            f"Question ({q_tag}):\n{instructions}\n\n"
            f"Options:\n{options_block}\n\n"
            f"{ending}"
        )
        think_body = LATENT_REG_TOKENS if latent_registers else ""
        prompt = (
            f"<|im_start|>system\n{sys_prompt}<|im_end|>\n"
            f"<|im_start|>user\n{user_content}<|im_end|>\n"
            f"<|im_start|>assistant\n<think>\n{think_body}\n</think>\n\n"
        )
        return prompt, labels, anchors

    @staticmethod
    def extract_anchor_probs(
        parsed: dict[str, Any],
        labels: list[str],
        anchors: list[str],
        temperature: float = 1.0,
    ) -> tuple[dict[str, float], int]:
        """Compute native conditional softmax over declared option anchors from vLLM top_logprobs."""
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("vLLM completion response missing choices[0]")
        lp_obj = choices[0].get("logprobs")
        if not isinstance(lp_obj, dict):
            raise TypeError("vLLM completion response missing logprobs")
        top_lps = lp_obj.get("top_logprobs")
        if not isinstance(top_lps, list) or not top_lps or not isinstance(top_lps[0], dict):
            raise ValueError("vLLM completion response missing top_logprobs[0]")
        lp_dict = top_lps[0]

        anchor_set = set(anchors)
        anchor_lp: dict[str, float] = {}
        min_obs: float | None = None
        for tok, lp in lp_dict.items():
            if isinstance(lp, bool) or not isinstance(lp, (int, float)) or not math.isfinite(lp):
                continue
            lp_f = float(lp)
            min_obs = lp_f if min_obs is None else min(min_obs, lp_f)
            norm = str(tok).strip()
            if norm in anchor_set:
                prev = anchor_lp.get(norm)
                if prev is None or lp_f > prev:
                    anchor_lp[norm] = lp_f

        if not anchor_lp:
            raise ValueError("no declared option anchor found in vLLM top_logprobs")

        tail_floor = (min_obs if min_obs is not None else -20.0) - 4.0
        scaled = [anchor_lp.get(anc, tail_floor) / temperature for anc in anchors]
        mx = max(scaled)
        exps = [math.exp(max(-60.0, s - mx)) for s in scaled]
        z = sum(exps)
        if not math.isfinite(z) or z <= 0.0:
            raise ValueError("non-positive softmax partition sum")
        return {lab: float(e / z) for lab, e in zip(labels, exps)}, len(anchor_lp)

    def _run_vllm_direct(self, task: Any) -> DecisionResult:
        headers, auth_err = self._auth_headers()
        if auth_err is not None or headers is None:
            return DecisionResult(
                adapter=self.name, ok=False, error=auth_err,
                probs_source="native", model=self.model,
            )

        latent_regs = bool(self._opt("latent_registers", self.latent_registers))
        max_lp = int(self._opt("max_logprobs", self.max_logprobs))
        qtype = str(task.question["type"]).strip().lower()
        base_temp = _validate_positive_temperature(self._opt("temperature", self.temperature))
        calibration = self._get_calibration()
        temp = _resolve_temperature(calibration, qtype, len(task.labels), base_temp)

        prompt, labels, anchors = self.build_prompt(task, latent_registers=latent_regs)
        top_k = min(max_lp, max(128, len(labels) + 8))
        payload = {
            "model": self.model,
            "prompt": prompt,
            "max_tokens": 1,
            "temperature": 0.0,
            "logprobs": top_k,
        }
        try:
            status, parsed, latency = http_post_json(
                f"{self.endpoint}/v1/completions", payload, headers, self.timeout_s
            )
        except ConnectionError as exc:
            return DecisionResult(
                adapter=self.name, ok=False, error=str(exc),
                probs_source="native", model=self.model, request_body=payload,
            )

        res = DecisionResult(
            adapter=self.name,
            ok=False,
            status=status,
            latency_s=latency,
            probs_source="native",
            model=str(parsed.get("model") or self.model) if isinstance(parsed, dict) else self.model,
            raw=parsed,
            request_body=payload,
        )
        if status != 200 or not isinstance(parsed, dict):
            res.error = f"HTTP {status}: {str(parsed)[:300]}"
            return res

        usage_raw = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        in_tok = usage_raw.get("prompt_tokens", usage_raw.get("input_tokens"))
        out_tok = usage_raw.get("completion_tokens", usage_raw.get("output_tokens"))
        if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0:
            res.usage["input_tokens"] = in_tok
        if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
            res.usage["output_tokens"] = out_tok

        try:
            probs, hits = self.extract_anchor_probs(parsed, labels, anchors, temperature=temp)
        except (TypeError, ValueError) as exc:
            res.error = f"vLLM parse failed: {exc}"
            return res

        res.probs = probs
        res.raw = {
            "response": parsed,
            "runtime": {
                "transport": "vllm_direct_completions",
                "latent_registers": latent_regs,
                "temperature": temp,
                "max_logprobs": top_k,
                "option_count": len(labels),
                "anchor_hit_count": hits,
                "calibration_version": calibration.get("calibration_version") if calibration else None,
                "probability_origin": "native-option-anchor-softmax",
            },
        }
        res.ok = True
        return res

    def _run_systemone(self, task: Any) -> DecisionResult:
        headers, auth_err = self._auth_headers()
        if auth_err is not None or headers is None:
            return DecisionResult(
                adapter=self.name, ok=False, error=auth_err,
                probs_source="native", model=self.model,
            )

        qtype = str(task.question["type"]).strip().lower()
        instructions = str(task.question.get("instructions") or "")
        criteria = task.question.get("criteria")
        labels = [str(label) for label in task.labels]

        q_spec: dict[str, Any] = {"type": qtype, "instructions": instructions}
        if criteria is not None:
            q_spec["criteria"] = criteria
        elif qtype == "choice":
            q_spec["criteria"] = {lab: lab for lab in labels}

        body = {
            "model": self.model,
            "state": task.state,
            "questions": {"decision": q_spec},
        }
        try:
            status, parsed, latency = http_post_json(
                f"{self.endpoint}/v1/systemone", body, headers, self.timeout_s
            )
        except ConnectionError as exc:
            return DecisionResult(
                adapter=self.name, ok=False, error=str(exc),
                probs_source="native", model=self.model, request_body=body,
            )

        res = DecisionResult(
            adapter=self.name,
            ok=False,
            status=status,
            latency_s=latency,
            probs_source="native",
            model=str(parsed.get("model") or self.model) if isinstance(parsed, dict) else self.model,
            raw=parsed,
            request_body=body,
        )
        if status != 200 or not isinstance(parsed, dict):
            res.error = f"HTTP {status}: {str(parsed)[:300]}"
            return res

        answers = parsed.get("answers")
        ans = answers.get("decision") if isinstance(answers, dict) else None
        if not isinstance(ans, dict):
            res.error = "missing 'answers.decision'"
            return res
        if ans.get("type") != qtype:
            res.error = f"native answer type mismatch: got {ans.get('type')!r}, want {qtype!r}"
            return res

        usage_raw = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        in_tok = usage_raw.get("input_tokens", usage_raw.get("prompt_tokens"))
        out_tok = usage_raw.get("output_tokens", usage_raw.get("completion_tokens"))
        if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0:
            res.usage["input_tokens"] = in_tok
        if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
            res.usage["output_tokens"] = out_tok

        try:
            if qtype == "noul":
                p = ans["noul"]
                if isinstance(p, bool) or not isinstance(p, (int, float)):
                    raise ValueError("noul must be numeric")
                pf = float(p)
                if not math.isfinite(pf) or not (0.0 <= pf <= 1.0):
                    raise ValueError(f"noul out of [0,1]: {pf}")
                res.probs = {"no": 1.0 - pf, "yes": pf}
            elif qtype == "choice":
                if ans.get("choice") not in labels:
                    raise ValueError(f"invalid native choice {ans.get('choice')!r}")
                probs = ans.get("probabilities")
                if not isinstance(probs, dict):
                    raise ValueError("choice answer missing probabilities")
                # Preserve raw values; the shared harness owns sum validation.
                res.probs = probs
            elif qtype == "score":
                probs = ans.get("probabilities")
                if not isinstance(probs, dict):
                    raise ValueError("score answer missing probabilities")
                res.probs = probs
            else:
                raise ValueError(f"unsupported question type: {qtype!r}")
        except (KeyError, TypeError, ValueError) as exc:
            res.error = f"answer parse failed: {exc}"
            return res

        res.raw = {
            "response": parsed,
            "runtime": {
                "transport": "systemone_http",
                "probability_origin": "native-systemone",
            },
        }
        res.ok = True
        return res

    def run(self, task: Any) -> DecisionResult:
        """Execute one JevBench task without retrying or raising."""
        t0 = time.perf_counter()
        try:
            mode = str(self._opt("mode", self.mode)).strip().lower()
            if mode == "vllm_direct":
                return self._run_vllm_direct(task)
            if mode == "systemone":
                return self._run_systemone(task)
            return DecisionResult(
                adapter=self.name,
                ok=False,
                error=f"unsupported mode: {mode!r} (expected 'vllm_direct' or 'systemone')",
                probs_source="native",
                model=self.model,
                latency_s=time.perf_counter() - t0,
            )
        except Exception as exc:  # noqa: BLE001 — runner contract requires ok=False instead of raising
            return DecisionResult(
                adapter=self.name,
                ok=False,
                error=f"{type(exc).__name__}: {str(exc)[:300]}",
                probs_source="native",
                model=self.model,
                latency_s=time.perf_counter() - t0,
            )

    def reserve_estimate(self, task: Any) -> float | None:
        if self.price_input_per_m is None or self.price_output_per_m is None:
            return 0.0
        est = (100_000.0 * float(self.price_input_per_m) / 1e6) + (
            4_000.0 * float(self.price_output_per_m) / 1e6
        )
        if not math.isfinite(est) or est < 0.0:
            return None
        return est
