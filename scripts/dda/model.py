"""统一数据模型（节点、调用边、证据、链路指标与风险发现）。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum

from .interval import Interval
from .redact import redact_raw, redact_text


class SourceKind(str, Enum):
    EXPLICIT = "EXPLICIT"
    PLACEHOLDER_DEFAULT = "PLACEHOLDER_DEFAULT"
    FRAMEWORK_DEFAULT = "FRAMEWORK_DEFAULT"
    CODE_LITERAL = "CODE_LITERAL"
    UNBOUNDED = "UNBOUNDED"
    UNKNOWN = "UNKNOWN"


IDEMPOTENT = "IDEMPOTENT"
NON_IDEMPOTENT = "NON_IDEMPOTENT"
METHOD_CLASSES = (IDEMPOTENT, NON_IDEMPOTENT)
# HTTP 语义上的幂等方法；具体重试机制是否覆盖由 RetryPolicy.applies_to_methods 决定
IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}


def method_class(m: str | None) -> str | None:
    if not m:
        return None
    return IDEMPOTENT if m.upper() in IDEMPOTENT_METHODS else NON_IDEMPOTENT


def stable_id(*parts: str, n: int = 10) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:n]


@dataclass(frozen=True)
class Evidence:
    file: str
    line: int
    key: str
    raw: str
    note: str = ""

    def __post_init__(self) -> None:
        # 证据原文在创建时即脱敏，任何出口（报告/explain/dump）都拿不到密钥原文。
        object.__setattr__(self, "raw", redact_raw(self.key, self.raw))
        if self.note:
            object.__setattr__(self, "note", redact_text(self.note))

    @property
    def id(self) -> str:
        # 同一行的方法注解和参数可以具有相同 key，原文仍是不同证据。
        return stable_id(self.file, str(self.line), self.key, self.raw)

    @property
    def loc(self) -> str:
        return f"{self.file}:{self.line}" if self.line else self.file

    def to_json(self) -> dict:
        d = {"id": self.id, "file": self.file, "line": self.line, "key": self.key, "raw": self.raw[:200]}
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class TimeValue:
    interval: Interval
    source: SourceKind
    evidence: list[Evidence] = field(default_factory=list)
    note: str = ""

    def to_json(self) -> dict:
        return {"interval": self.interval.to_json(), "source": self.source.value,
                "evidence": [e.id for e in self.evidence], "note": self.note}


@dataclass
class RetryPolicy:
    mechanism: str                      # resilience4j / feign-retryer / gateway-retry / lb-retry / ribbon / axios-retry / custom-interceptor
    attempts: Interval                  # 总尝试次数（含首次）
    backoff_ms: list[Interval]          # 第 k 次重试前的等待（已含抖动上限），长度 = max_attempts-1
    jitter: bool
    exponential: bool
    applies_to_methods: set[str] | None  # None = 不区分方法
    confidence: str
    source: SourceKind
    evidence: list[Evidence] = field(default_factory=list)
    endpoints: list[str] | None = None  # 只对这些 Endpoint(“METHOD path”) 生效；None = 整条边
    order: int = 50                     # 嵌套顺序：小 = 外层
    conditions: list[str] = field(default_factory=list)
    backoff_applicable: bool = True     # False 表示机制本身无退避配置项（如 LoadBalancer / Ribbon）
    shared_deadline: TimeValue | None = None  # 仅约束本层及内层重试的共享预算（如 axios-retry shouldResetTimeout=false）

    def applies(self, mc: str, edge_methods: set[str | None]) -> bool:
        """该机制在方法类 mc 下是否会重试。"""
        if self.endpoints:
            ep_mcs = {
                method_class(ep.split(" ", 1)[0]) if not ep.startswith("ANY ") else None
                for ep in self.endpoints
            }
            if None not in ep_mcs and mc not in ep_mcs:
                return False
        methods = edge_methods
        if self.applies_to_methods is None:
            return True
        allowed = {m.upper() for m in self.applies_to_methods}
        known = {m for m in methods if m}
        if mc == IDEMPOTENT:
            cands = {m for m in known if method_class(m) == IDEMPOTENT}
            if not cands:
                # 边上方法全已知且无幂等方法时，该变体不走此边；全未知才用代表方法。
                return not known and "GET" in allowed
        else:
            cands = {m for m in known if method_class(m) == NON_IDEMPOTENT}
            if not cands:
                return not known and "POST" in allowed
        return bool(cands & allowed)

    def to_json(self) -> dict:
        d = {"mechanism": self.mechanism, "attempts": self.attempts.to_json(),
             "backoff_ms": [b.to_json() for b in self.backoff_ms], "jitter": self.jitter,
             "exponential": self.exponential,
             "applies_to_methods": sorted(self.applies_to_methods) if self.applies_to_methods is not None else None,
             "confidence": self.confidence, "source": self.source.value,
             "endpoints": self.endpoints, "conditions": list(self.conditions),
             "evidence": [e.id for e in self.evidence]}
        if self.shared_deadline is not None:
            d["shared_deadline"] = self.shared_deadline.to_json()
        return d


@dataclass
class TimeoutPolicy:
    connect: TimeValue | None = None
    read: TimeValue | None = None
    total_per_attempt: TimeValue | None = None   # TimeLimiter / axios timeout
    effective: bool = True                       # total_per_attempt 是否生效
    ineffective_reason: str = ""
    label: str = ""                              # "connect+read" / "connect+response" / "timeout"
    total_deadline: TimeValue | None = None      # 包含本边所有重试与退避的共享预算

    def to_json(self) -> dict:
        return {"connect": self.connect.to_json() if self.connect else None,
                "read": self.read.to_json() if self.read else None,
                "total_per_attempt": self.total_per_attempt.to_json() if self.total_per_attempt else None,
                "total_deadline": self.total_deadline.to_json() if self.total_deadline else None,
                "effective": self.effective, "ineffective_reason": self.ineffective_reason, "label": self.label}


@dataclass
class Endpoint:
    method: str | None
    path: str
    evidence: Evidence | None = None
    idempotency_evidence: list[Evidence] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.method or 'ANY'} {self.path}"


@dataclass
class Node:
    id: str
    kind: str              # FE / GW / SVC / RES / EXT
    name: str
    module_path: str = ""
    port: int | None = None
    local_ms: Interval = Interval.ZERO
    resources: list[str] = field(default_factory=list)
    work: TimeValue | None = None   # RES/EXT 节点自身最坏耗时
    ops: int = 1                    # RES：每请求访问次数

    def to_json(self) -> dict:
        d = {"id": self.id, "kind": self.kind, "name": self.name, "module_path": self.module_path,
             "port": self.port, "local_ms": self.local_ms.to_json(), "resources": self.resources}
        if self.work:
            d["work"] = self.work.to_json()
            d["ops"] = self.ops
        return d


@dataclass
class Edge:
    id: str
    caller: str
    callee: str
    kind: str                       # FE_GW / FE_SVC / GW_SVC / FEIGN
    client_name: str
    endpoints: list[Endpoint] = field(default_factory=list)
    timeout: TimeoutPolicy = field(default_factory=TimeoutPolicy)
    retries: list[RetryPolicy] = field(default_factory=list)
    idempotency_evidence: list[Evidence] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    extra_caps: list[tuple[str, TimeValue]] = field(default_factory=list)  # 其他单次上限（如断路器默认 TimeLimiter）
    binding_status: str = "RESOLVED"
    binding_evidence: list[Evidence] = field(default_factory=list)
    request_scope: str = ""
    analysis_gaps: list[str] = field(default_factory=list)
    retry_status: str = "KNOWN"
    route_ids: list[str] | None = None

    def methods(self) -> set[str | None]:
        return {e.method.upper() if e.method else None for e in self.endpoints}

    def to_json(self) -> dict:
        return {"id": self.id, "caller": self.caller, "callee": self.callee, "kind": self.kind,
                "client_name": self.client_name,
                "binding_status": self.binding_status,
                "binding_evidence": [e.id for e in self.binding_evidence],
                "request_scope": self.request_scope, "analysis_gaps": list(self.analysis_gaps),
                "retry_status": self.retry_status, "route_ids": self.route_ids,
                "endpoints": [{"method": e.method, "path": redact_text(e.path), "evidence": e.evidence.id if e.evidence else None,
                               "idempotency_evidence": [ev.id for ev in e.idempotency_evidence]}
                              for e in self.endpoints],
                "timeout": self.timeout.to_json(),
                "extra_caps": [{"label": l, "value": v.to_json()} for l, v in self.extra_caps],
                "retries": [r.to_json() for r in self.retries],
                "idempotency_evidence": [e.id for e in self.idempotency_evidence],
                "evidence": [e.id for e in self.evidence]}


@dataclass
class Chain:
    id: str
    entry: str
    nodes: list[str]
    edges: list[str]
    method_class: str
    has_siblings: bool = False
    truncated_cycle: bool = False
    note: str = ""
    truncated_depth: bool = False
    analysis_gaps: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"id": self.id, "entry": self.entry, "nodes": self.nodes, "edges": self.edges,
                "method_class": self.method_class, "has_siblings": self.has_siblings,
                "truncated_cycle": self.truncated_cycle, "truncated_depth": self.truncated_depth,
                "note": self.note, "analysis_gaps": list(self.analysis_gaps)}


@dataclass
class EdgeMetrics:
    edge_id: str
    cap: Interval
    attempts: Interval
    backoff_total: Interval
    observed: Interval
    callee_work: Interval
    zombie: Interval
    concurrent_dup: Interval
    response_cap: Interval | None = None
    observed_wall: Interval | None = None
    connect_cap: Interval | None = None

    def to_json(self) -> dict:
        d = {"edge_id": self.edge_id, "cap": self.cap.to_json(), "attempts": self.attempts.to_json(),
             "backoff_total": self.backoff_total.to_json(), "observed": self.observed.to_json(),
             "callee_work": self.callee_work.to_json(), "zombie": self.zombie.to_json(),
             "concurrent_dup": self.concurrent_dup.to_json()}
        if self.response_cap is not None:
            d["response_cap"] = self.response_cap.to_json()
        if self.observed_wall is not None:
            d["observed_wall"] = self.observed_wall.to_json()
        if self.connect_cap is not None:
            d["connect_cap"] = self.connect_cap.to_json()
        return d


@dataclass
class ChainMetrics:
    chain_id: str
    user_worst: Interval
    amplification: Interval
    edges: list[EdgeMetrics]
    max_zombie: Interval
    completeness: float | None
    formula_trace: list[str]
    user_worst_wall: Interval | None = None

    def to_json(self) -> dict:
        d = {"chain_id": self.chain_id, "user_worst": self.user_worst.to_json(),
             "amplification": self.amplification.to_json(), "max_zombie": self.max_zombie.to_json(),
             "completeness": round(self.completeness, 3) if self.completeness is not None else None,
             "edges": [e.to_json() for e in self.edges], "formula_trace": self.formula_trace}
        if self.user_worst_wall is not None:
            d["user_worst_wall"] = self.user_worst_wall.to_json()
        return d


SEVERITY_ORDER = {"INFO": 0, "LOW": 1, "MED": 2, "HIGH": 3}


@dataclass
class Finding:
    rule: str
    severity: str
    certainty: str
    edge_ids: list[str]
    message: str
    evidence: list[Evidence]
    suggestion: str
    method_class: str | None = None
    chain_ids: list[str] = field(default_factory=list)
    suppressed: bool = False
    suppress_reason: str = ""
    gate_eligible: bool = True
    assumptions: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.certainty != "DEFINITE":
            self.gate_eligible = False

    @property
    def key(self) -> tuple:
        return (self.rule, tuple(self.edge_ids), self.method_class, self.message)

    def to_json(self) -> dict:
        return {"rule": self.rule, "severity": self.severity, "certainty": self.certainty,
                "method_class": self.method_class, "edge_ids": self.edge_ids, "chain_ids": sorted(self.chain_ids),
                "message": redact_text(self.message), "evidence": [e.id for e in self.evidence],
                "suggestion": redact_text(self.suggestion), "suppressed": self.suppressed, "suppress_reason": redact_text(self.suppress_reason),
                "gate_eligible": self.gate_eligible, "assumptions": list(self.assumptions)}


@dataclass
class Unresolved:
    kind: str       # PLACEHOLDER / DYNAMIC_CODE / REMOTE_CONFIG / PARSE_ERROR / BLINDSPOT / UNKNOWN_VERSION / UNMATCHED
    message: str
    evidence: list[Evidence] = field(default_factory=list)
    impact: str = ""

    def to_json(self) -> dict:
        return {"kind": self.kind, "message": redact_text(self.message), "evidence": [e.id for e in self.evidence],
                "impact": redact_text(self.impact)}
