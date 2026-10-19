"""Per-node model binding scope.

The executor resolves a node's declared ``model_profile`` name against the engine's
``ModelProfile`` registry and installs it here for the duration of that node's invocation.
Structured LLM nodes consult :func:`current_model_profile` at call time:

- built with ``llm_factory`` → the factory is invoked with the profile's model/temperature
  (instances cached per model name);
- plain-callable client → the resolved profile rides on ``LLMRequest.metadata['model_profile']``;
- fixed LangChain ``llm=`` client → **loud error** (RC1): a fixed client cannot honor a profile,
  and silently preferring the client would be a silent downgrade.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Mapping, Optional

from ai_workflow_engine.models import ModelProfile

_ACTIVE_MODEL_PROFILE: ContextVar[Optional[ModelProfile]] = ContextVar(
    "workflow_model_profile", default=None
)


@contextmanager
def model_profile_scope(profile: Optional[ModelProfile]) -> Iterator[None]:
    token = _ACTIVE_MODEL_PROFILE.set(profile)
    try:
        yield
    finally:
        _ACTIVE_MODEL_PROFILE.reset(token)


def current_model_profile() -> Optional[ModelProfile]:
    return _ACTIVE_MODEL_PROFILE.get()


def capability_contract_fingerprint(registry: Any, name: str) -> str:
    """The same declared worker contract for static nodes and frozen plan units."""
    import hashlib
    import json

    spec, _ = registry.get(name)
    contract = spec.model_dump(mode="json")
    contract["input_schema"] = spec.input_model.model_json_schema() if spec.input_model else None
    contract["output_schema"] = spec.output_model.model_json_schema() if spec.output_model else None
    return hashlib.sha256(json.dumps(
        contract, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()


def execution_binding_fingerprints(
    definition: Any,
    profiles: Mapping[str, ModelProfile],
    workflows: Mapping[str, Any],
    registry: Any = None,
) -> dict[str, str]:
    """Bind resolved selections for every declared role, without persisting config.

    Profile aliases are not identities: their effective provider/model/effort and
    other declared settings must be unchanged on ordinary durable continuation.
    Unused profiles do not affect a workflow. Child definitions are included even
    when the parent's own graph is unchanged. Explicit local forks remain separate.
    """
    import hashlib
    import json

    def fingerprint(value: Any) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    bindings: dict[str, str] = {}
    seen: set[str] = set()

    def visit(machine: Any) -> None:
        if machine.workflow_id in seen:
            return
        seen.add(machine.workflow_id)
        if machine.workflow_id != definition.workflow_id:
            bindings[f"definition:{machine.workflow_id}"] = fingerprint(
                machine.model_dump(mode="json", exclude={"execution_bindings"})
            )
        for node in machine.nodes:
            if registry is not None:
                from ai_workflow_engine.machine_compiler import WorkflowMachineCompiler

                for name in WorkflowMachineCompiler._required_capabilities(node):
                    if name not in registry.names():
                        continue  # normal preflight owns the missing-capability error
                    bindings[f"capability:{machine.workflow_id}:{name}"] = capability_contract_fingerprint(registry, name)
            if node.model_profile:
                selected = profiles.get(node.model_profile)
                if selected is None:
                    # Registration/preflight owns the existing typed failure.
                    # A missing formerly bound alias still changes this digest
                    # and therefore refuses durable delivery before claiming.
                    continue
                bindings[f"model:{machine.workflow_id}:{node.id}"] = fingerprint(
                    selected.model_dump(mode="json")
                )
            if node.subworkflow is not None:
                child = workflows.get(node.subworkflow.workflow_id)
                if child is not None:
                    visit(child)

    visit(definition)
    return dict(sorted(bindings.items()))
