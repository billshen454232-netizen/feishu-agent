"""HTTP client for the optional Python-side Team KB reranker."""
from __future__ import annotations

import json
import logging
import math
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

logger = logging.getLogger(__name__)
DEFAULTS = {
    "enabled": False,
    "url": "http://127.0.0.1:8092/rerank",
    "model": "BAAI/bge-reranker-v2-m3",
    "timeout_ms": 1500,
    "candidate_k": 18,
    "hybrid": True,
    "score_scale": "probability",
    "prefetch_min_score": 0.60,
}
MAX_RESPONSE_BYTES = 64 * 1024


def parse_config(config):
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("ai.json 的 pi.reranker 必须是对象")
    settings = {key: config.get(key, default) for key, default in DEFAULTS.items()}
    for key, default in DEFAULTS.items():
        if (type(settings[key]) not in (int, float) if key == "prefetch_min_score"
                else type(settings[key]) is not type(default)):
            raise ValueError(f"ai.json 的 pi.reranker.{key} 类型不合法")
        if isinstance(default, str):
            settings[key] = settings[key].strip()
    for key, low, high in (("timeout_ms", 200, 10000), ("candidate_k", 4, 40)):
        settings[key] = max(low, min(high, settings[key]))
    if settings["score_scale"] not in ("probability", "logit"):
        raise ValueError("ai.json 的 pi.reranker.score_scale 须为 probability 或 logit")
    if not 0 <= settings["prefetch_min_score"] <= 1:
        raise ValueError("ai.json 的 pi.reranker.prefetch_min_score 须在 0–1 之间")
    return settings


def relevance_probability(score, scale):
    """Normalize for thresholding without changing the scores used by ordinary search."""
    if scale == "probability" and 0 <= score <= 1:
        return score
    # BGE can also serve raw logits. An out-of-range batch identifies that scale.
    exp = math.exp(-abs(score))
    return exp / (1 + exp) if score < 0 else 1 / (1 + exp)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Reranker:
    @classmethod
    def from_config(cls, cfg):
        settings = parse_config(cfg)
        if not settings["enabled"] or not settings["url"]:
            return None
        return cls(**{key: value for key, value in settings.items() if key != "enabled"})

    def __init__(self, *, url, model, timeout_ms, candidate_k, hybrid,
                 score_scale=DEFAULTS["score_scale"], prefetch_min_score=DEFAULTS["prefetch_min_score"]):
        self.url, self.model, self.timeout_ms = url, model, timeout_ms
        self.candidate_k, self.hybrid = candidate_k, hybrid
        self.score_scale, self.prefetch_min_score = score_scale, prefetch_min_score

    @property
    def config_key(self):
        return (self.url, self.model, self.timeout_ms, self.candidate_k, self.hybrid,
                self.score_scale, self.prefetch_min_score)

    def rerank(self, query, documents):
        """Return scores indexed by input order, or None if the batch failed."""
        if not documents:
            return []
        try:
            endpoint = urlsplit(self.url)
            if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
                raise ValueError("invalid endpoint")
            handlers = [_NoRedirect()]
            if endpoint.hostname in ("127.0.0.1", "localhost", "::1"):
                handlers.append(ProxyHandler({}))
            payload = json.dumps({"model": self.model, "query": query, "documents": documents},
                                 ensure_ascii=False).encode("utf-8")
            request = Request(self.url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with build_opener(*handlers).open(request, timeout=self.timeout_ms / 1000.0) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
            data = json.loads(body)
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list) or len(results) != len(documents):
                raise ValueError("invalid results")
            scores = {}
            for result in results:
                if not isinstance(result, dict):
                    raise ValueError("invalid result")
                idx, score = result.get("index"), result.get("relevance_score")
                if type(idx) is not int or not 0 <= idx < len(documents) or idx in scores:
                    raise ValueError("invalid index")
                if type(score) not in (float, int) or not math.isfinite(score):
                    raise ValueError("invalid score")
                scores[idx] = float(score)
            return [scores[idx] for idx in range(len(documents))]
        except Exception as exc:
            logger.warning("Team KB rerank failed (%s)", type(exc).__name__)
            return None
