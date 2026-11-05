"""Run-scoped accepted values: the reference-backed state core (S1).

Execution state, snapshots and results hold compact :class:`ValueRef` s. Every accepted
value is admitted once, projected to JSON and published through the EXISTING
``CheckpointStore`` value port (``put_value``/``load_value``). A node receives a FRESH
private decode of only the values it selects, so accepted history is immutable by
construction and a handler may mutate its own input without touching history or an equal
sibling slot.

Admission is deliberately narrow and loud. Admitted: JSON-native data (None, bool, int,
finite float, str, list, dict with str keys) and pydantic model instances, which are
stored as their JSON projection. Refused, naming node and slot: ImageInput transport
payloads (instance check; media travel as EvidenceRefs), raw bytes (checked on each model's
Python-mode projection — serializers applied, excluded/private fields omitted, exactly the
existing persisted-projection guard — BEFORE its JSON projection, so a serializer cannot
launder bytes into text), runtime resources, and, outside a model, any value whose type
JSON would silently change (tuple, set, datetime, Decimal, Enum, dataclass, dict/list
subclasses, arbitrary objects).

A run without a durable store keeps its values in its own in-memory value map: memory
only, no disk. There is no cache, proxy, codec or shared decoded object here.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ValueRef",
    "AggregateElement",
    "NodeAggregate",
    "compose_aggregate",
    "CommittedRecordRef",
    "RunValuesBinding",
    "ValueAdmissionError",
    "ValueReferenceError",
    "RunValues",
    "admit_value",
    "canonical_value_digest",
]


class ValueRef(BaseModel):
    """Compact reference to one immutable accepted value of a run.

    A ref is never authority by itself: a read also requires the run's value owner to
    hold it as a member (published by the run, or adopted from its committed record).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str = Field(min_length=1)
    size: int = Field(ge=0)


class AggregateElement(BaseModel):
    """One element of a planner/fanout visit: its key and the reference to its body (S2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(min_length=1)
    ref: ValueRef


class NodeAggregate(BaseModel):
    """S2: the committed elements of ONE planner or fanout visit.

    A plan's task outputs by key (``"<planner>.<task>"``), a fanout's kept items by input
    index. This row metadata, never the stored body, carries the visit's element membership:
    every builder enumerates it without decoding a body, a progress count reads it with zero
    decodes, and a one-element read decodes exactly that element.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["plan", "fanout"]
    elements: List[AggregateElement] = Field(default_factory=list)


def compose_aggregate(aggregate: NodeAggregate, stored: Any, resolve: Callable[[Any], Any]) -> Any:
    """Today's JSON of an aggregate visit, composed from its committed elements.

    A fanout is its kept item bodies in order; a plan is its stored metadata-only value with
    ``metadata.task_outputs`` filled from the elements. Each element is a fresh selected
    decode through ``resolve`` (integrity checked); nothing is cached. This is an explicit
    WHOLE selected use: it costs every element it decodes.
    """

    if aggregate.kind == "fanout":
        return [resolve(element.ref) for element in aggregate.elements]
    plan = dict(stored) if isinstance(stored, dict) else stored
    if isinstance(plan, dict):
        metadata = dict(plan.get("metadata") or {})
        metadata["task_outputs"] = {element.key: resolve(element.ref) for element in aggregate.elements}
        plan["metadata"] = metadata
    return plan


class CommittedRecordRef(BaseModel):
    """The exact trusted record a compact result binds to (amendment 2).

    ``kind`` names the existing record: a durable delivery commit, a durable wait
    registration, a terminal native manifest revision, or (in process only) the memory-only
    owner's retained association. ``identity`` locates it; ``digest`` is the derived binding
    digest of the result association, kept OUTSIDE the content it hashes.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(pattern="^(delivery_commit|wait_registration|manifest|memory)$")
    identity: Dict[str, Any] = Field(default_factory=dict)
    digest: str = Field(min_length=1)


class RunValuesBinding(BaseModel):
    """Serializable run binding of a compact result: never a path or a store object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    namespace: str = Field(min_length=1)
    incarnation: str = Field(min_length=1)
    record: Optional[CommittedRecordRef] = None


class ValueAdmissionError(ValueError):
    """A produced value is not an admitted accepted value (refused loudly at publication)."""


class ValueReferenceError(ValueError):
    """A value reference is missing, corrupt, foreign, or not a member of this run."""


def _value_json(value: Any) -> bytes:
    # The one canonical accepted-value encoding (identical to the value port's).
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_value_digest(projected: Any) -> tuple[str, int]:
    """Digest and encoded size of an ALREADY admitted JSON projection."""

    encoded = _value_json(projected)
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def _refuse(node: str, slot: str, path: str, reason: str) -> ValueAdmissionError:
    where = path if path == slot else f"{slot} at {path}"
    return ValueAdmissionError(
        f"node {node!r} {where}: {reason} — accepted values are JSON-native data or pydantic "
        "models; put runtime resources in adapters and carry other types inside a model"
    )


def _project(value: Any, *, node: str, slot: str, path: str) -> Any:
    """JSON projection; unchanged subtrees are returned as-is (no needless copy)."""

    kind = type(value)
    if value is None or kind is str or kind is bool or kind is int:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise _refuse(node, slot, path, f"non-finite float {value!r} is not JSON")
        return value
    if kind is list:
        projected: Optional[list] = None
        for index, item in enumerate(value):
            converted = _project(item, node=node, slot=slot, path=f"{path}[{index}]")
            if converted is not item and projected is None:
                projected = list(value[:index])
            if projected is not None:
                projected.append(converted)
        return value if projected is None else projected
    if kind is dict:
        mapped: Optional[dict] = None
        for index, (key, item) in enumerate(value.items()):
            if type(key) is not str:
                raise _refuse(node, slot, path, f"dict key {key!r} ({type(key).__name__}) is not a str")
            converted = _project(item, node=node, slot=slot, path=f"{path}.{key}")
            if converted is not item and mapped is None:
                mapped = {}
                for prior_key, prior_item in list(value.items())[:index]:
                    mapped[prior_key] = prior_item
            if mapped is not None:
                mapped[key] = converted
        return value if mapped is None else mapped
    if isinstance(value, BaseModel):
        from ai_workflow_engine.byte_safety import assert_byte_safe

        # The persisted projection guard: serializers applied, excluded/private omitted.
        try:
            assert_byte_safe(value.model_dump(mode="python"), mode="persist", path=f"{node}.{path}")
        except ValueError as exc:
            raise ValueAdmissionError(f"node {node!r} {slot}: {exc}") from exc
        # The model's own declared serialization; its types come back at a typed
        # input_model boundary. JSON mode output is plain JSON data by construction.
        return value.model_dump(mode="json")
    raise _refuse(node, slot, path, f"{kind.__module__}.{kind.__qualname__} is not an admitted value")


def _refuse_transport(value: Any, *, node: str, slot: str, path: str, seen: set, image_type: type) -> None:
    """ImageInput transport payloads never become accepted values (instance check; an
    excluded model field is not persisted and is skipped)."""

    if isinstance(value, image_type):
        raise _refuse(node, slot, path, "ImageInput transport payload (persist an EvidenceRef instead)")
    if id(value) in seen or value is None or type(value) in (str, int, float, bool):
        return
    seen.add(id(value))
    if isinstance(value, BaseModel):
        for name, field in type(value).model_fields.items():
            if field.exclude is True:
                continue
            _refuse_transport(getattr(value, name, None), node=node, slot=slot, path=f"{path}.{name}",
                              seen=seen, image_type=image_type)
        for key, item in (getattr(value, "__pydantic_extra__", None) or {}).items():
            _refuse_transport(item, node=node, slot=slot, path=f"{path}.{key}", seen=seen, image_type=image_type)
    elif isinstance(value, dict):
        for key, item in value.items():
            _refuse_transport(item, node=node, slot=slot, path=f"{path}.{key}", seen=seen, image_type=image_type)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            _refuse_transport(item, node=node, slot=slot, path=f"{path}[{index}]", seen=seen, image_type=image_type)


def admit_value(value: Any, *, node: str, slot: str) -> Any:
    """Admit one produced value: refuse loudly or return its JSON projection."""

    from ai_workflow_engine.transport_models import ImageInput

    _refuse_transport(value, node=node, slot=slot, path=slot, seen=set(), image_type=ImageInput)
    return _project(value, node=node, slot=slot, path=slot)


def _store_verifies_reads(store: Any) -> bool:
    """Built-in stores authenticate every read against the requested digest.

    The engine's own claim-fenced file wrapper delegates reads to such a store. Any other
    (custom) port is re-verified by the owner on every selected read.
    """
    from ai_workflow_engine.engine.checkpoints import InMemoryCheckpointStore, JsonlCheckpointStore

    builtin = (InMemoryCheckpointStore, JsonlCheckpointStore)
    if type(store) in builtin:
        return True
    from ai_workflow_engine.file_waits import _ClaimFencedCheckpointStore

    return type(store) is _ClaimFencedCheckpointStore and type(store.store) in builtin


class RunValues:
    """The ONE owner of a run's accepted values (published or adopted members).

    ``namespace`` is the run id the value port already scopes by. ``incarnation`` is
    minted once per run value owner; a durable run persists it in its native manifest.
    """

    def __init__(self, store: Any, namespace: str, *, durable: bool, incarnation: Optional[str] = None) -> None:
        if not namespace:
            raise ValueError("run values require a non-empty run namespace")
        self.store = store
        self.namespace = str(namespace)
        self.durable = durable
        self.incarnation = incarnation or secrets.token_hex(16)
        self._members: Dict[str, int] = {}
        self._verify_reads = not _store_verifies_reads(store)

    @classmethod
    def memory(cls, namespace: str, *, incarnation: Optional[str] = None) -> "RunValues":
        from ai_workflow_engine.engine.checkpoints import InMemoryCheckpointStore

        return cls(InMemoryCheckpointStore(), namespace, durable=False, incarnation=incarnation)

    # ---- membership -------------------------------------------------------------
    def is_member(self, ref: ValueRef) -> bool:
        return self._members.get(ref.digest) == ref.size

    def adopt(self, refs: Iterable[ValueRef]) -> None:
        """Committed references (a restored position or bound record) become members."""

        for ref in refs:
            known = self._members.get(ref.digest)
            if known is not None and known != ref.size:
                raise ValueReferenceError(f"value {ref.digest[:12]} size conflicts with this run's member")
            self._members[ref.digest] = ref.size

    # ---- publication / selection -----------------------------------------------
    def publish(self, value: Any, *, node: str, slot: str) -> ValueRef:
        projected = admit_value(value, node=node, slot=slot)
        return self.publish_projection(projected)

    def publish_projection(self, projected: Any) -> ValueRef:
        """Publish an already admitted JSON projection exactly once per digest."""

        encoded = _value_json(projected)
        digest = hashlib.sha256(encoded).hexdigest()
        size = len(encoded)
        if self._members.get(digest) != size:
            put_encoded = getattr(self.store, "_put_encoded_value", None)
            if put_encoded is not None:
                put_encoded(self.namespace, digest, encoded)
            else:
                stored = self.store.put_value(self.namespace, projected)
                if stored != digest:
                    raise ValueReferenceError(
                        "value port returned a non-canonical digest; reference-backed runs "
                        "require the canonical sha256 of the accepted JSON projection"
                    )
            self._members[digest] = size
        del encoded
        return ValueRef(digest=digest, size=size)

    def resolve(self, ref: Any) -> Any:
        """A FRESH private decode of one member value (integrity checked before use)."""

        if not isinstance(ref, ValueRef):
            ref = ValueRef.model_validate(ref)
        if not self.is_member(ref):
            raise ValueReferenceError(
                f"value {ref.digest[:12]}… is not a committed member of run {self.namespace!r} "
                "(foreign, substituted or unknown reference)"
            )
        try:
            value = self.store.load_value(self.namespace, ref.digest)
        except (KeyError, FileNotFoundError) as exc:
            raise ValueReferenceError(f"value {ref.digest[:12]}… is missing from run {self.namespace!r}") from exc
        except ValueError as exc:
            raise ValueReferenceError(f"value {ref.digest[:12]}… failed integrity: {exc}") from exc
        except OSError as exc:
            raise ValueReferenceError(f"value {ref.digest[:12]}… is unavailable: {exc}") from exc
        if self._verify_reads:
            encoded = _value_json(value)
            if hashlib.sha256(encoded).hexdigest() != ref.digest or len(encoded) != ref.size:
                raise ValueReferenceError(f"value {ref.digest[:12]}… failed integrity on read")
        return value

    # ---- portable form -----------------------------------------------------------
    def export_values(self, refs: Iterable[ValueRef]) -> Dict[str, Any]:
        exported: Dict[str, Any] = {}
        for ref in refs:
            if ref.digest not in exported:
                exported[ref.digest] = self.resolve(ref)
        return exported

    def import_values(self, values: Dict[str, Any], refs: Iterable[ValueRef]) -> None:
        """Import portable bodies, each authenticated against its digest and size."""

        wanted = {}
        for ref in refs:
            wanted[ref.digest] = ref.size
        for digest, size in wanted.items():
            if digest not in values:
                raise ValueReferenceError(f"portable data is missing value {digest[:12]}…")
            encoded = _value_json(values[digest])
            if hashlib.sha256(encoded).hexdigest() != digest or len(encoded) != size:
                raise ValueReferenceError(f"portable value {digest[:12]}… failed digest/integrity verification")
            self.publish_projection(values[digest])
        extra = set(values) - set(wanted)
        if extra:
            raise ValueReferenceError(f"portable data carries {len(extra)} unreferenced value(s)")
