import array
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import BaseModel, PrivateAttr, computed_field

from ai_workflow_engine.byte_safety import (
    assert_byte_safe,
    is_transport_data_uri,
    redact_transport_data_uris,
)
from ai_workflow_engine.models import EvidenceRef
from ai_workflow_engine.transport_models import ImageInput

pytestmark = pytest.mark.unit


def _image() -> ImageInput:
    return ImageInput(source="base64", data="aGk=", media_type="image/png")


def test_byte_safety_rejects_raw_transport_payloads_in_prompt_and_persist_modes():
    for mode in ("prompt", "persist"):
        with pytest.raises(ValueError, match="state contains raw bytes"):
            assert_byte_safe(b"raw", mode=mode)
        with pytest.raises(ValueError, match="ImageInput"):
            assert_byte_safe(_image(), mode=mode)


def test_byte_safety_validates_mapping_keys_values_and_subclass_attributes():
    with pytest.raises(ValueError, match=r"state\.<key 0> contains raw bytes"):
        assert_byte_safe({b"raw": "value"}, mode="prompt")

    class TaggedDict(dict):
        pass

    tagged = TaggedDict({"ok": True})
    tagged.hidden = b"raw"
    with pytest.raises(ValueError, match="state.hidden contains raw bytes"):
        assert_byte_safe(tagged, mode="prompt")

    class TaggedInt(int):
        pass

    number = TaggedInt(7)
    number.hidden = b"raw"
    with pytest.raises(ValueError, match="state.hidden contains raw bytes"):
        assert_byte_safe(number, mode="prompt")

    class TaggedStr(str):
        pass

    clean = TaggedStr("safe")
    assert_byte_safe(clean, mode="prompt")
    dirty = TaggedStr("safe")
    dirty.hidden = b"raw"
    with pytest.raises(ValueError, match="state.hidden contains raw bytes"):
        assert_byte_safe(dirty, mode="prompt")


def test_byte_safety_rejects_non_replayable_and_array_like_state():
    with pytest.raises(ValueError, match="non-replayable"):
        assert_byte_safe((item for item in [b"raw"]), mode="prompt")

    values = {"x": b"raw"}.values()
    with pytest.raises(ValueError, match="unsupported"):
        assert_byte_safe(values, mode="prompt")

    with pytest.raises(ValueError, match="unsupported"):
        assert_byte_safe(array.array("B", b"raw"), mode="prompt")


def test_byte_safety_walks_dataclass_non_field_attrs_and_pydantic_computed_values():
    @dataclass
    class Finding:
        title: str

        def __post_init__(self):
            self.raw = b"raw"

    with pytest.raises(ValueError, match="state.raw contains raw bytes"):
        assert_byte_safe(Finding("bad"), mode="prompt")

    class ModelWithComputedBytes(BaseModel):
        x: int = 1

        @computed_field
        @property
        def raw(self) -> bytes:
            return b"raw"

    with pytest.raises(ValueError, match="state.raw contains raw bytes"):
        assert_byte_safe(ModelWithComputedBytes(), mode="prompt")

    class ModelWithPrivateBytes(BaseModel):
        x: int = 1
        _raw: bytes = PrivateAttr(default=b"raw")

    with pytest.raises(ValueError, match="raw bytes"):
        assert_byte_safe(ModelWithPrivateBytes(), mode="prompt")


def test_byte_safety_converts_descriptor_failures_to_path_specific_value_errors():
    class Base:
        __slots__ = ("bad",)

    class Child(Base):
        @property
        def bad(self):
            raise RuntimeError("boom")

    with pytest.raises(ValueError, match=r"state\.bad could not be inspected: boom"):
        assert_byte_safe(Child(), mode="prompt")


def test_byte_safety_walks_wrapper_payloads_before_allowing_values():
    class Wrapped(Enum):
        RAW = b"raw"
        CLEAN = "clean"

    with pytest.raises(ValueError, match=r"state\.value contains raw bytes"):
        assert_byte_safe(Wrapped.RAW, mode="prompt")
    assert_byte_safe(Wrapped.CLEAN, mode="prompt")

    with pytest.raises(ValueError, match=r"state\.args\[0\] contains raw bytes"):
        assert_byte_safe(ValueError(b"raw"), mode="prompt")

    with pytest.raises(ValueError, match="ImageInput"):
        assert_byte_safe(partial(lambda image: image, _image()), mode="prompt")


def test_byte_safety_rejects_opaque_objects_even_with_custom_repr():
    class Empty:
        pass

    class ReprOnly:
        __slots__ = ()

        def __repr__(self) -> str:
            return f"ReprOnly({hex(id(self))})"

    with pytest.raises(ValueError, match="unsupported"):
        assert_byte_safe(Empty(), mode="prompt")
    with pytest.raises(ValueError, match="unsupported"):
        assert_byte_safe(ReprOnly(), mode="prompt")


def test_byte_safety_rejects_image_input_subclasses():
    """Task 1.6 / review residual R1: the old NAME-based check let `class Img(ImageInput)`
    walk through as a plain pydantic model whose base64 `data` str passed byte-safety."""

    class SneakyImage(ImageInput):
        pass

    sneaky = SneakyImage(source="base64", data="aGk=", media_type="image/png")

    with pytest.raises(ValueError, match="ImageInput"):
        assert_byte_safe(sneaky, mode="prompt")
    with pytest.raises(ValueError, match="ImageInput"):
        assert_byte_safe({"nested": [sneaky]}, mode="persist")


def test_byte_safety_validates_range_in_constant_time():
    """Task 1.6 / review residual R5: a range can only yield ints — validation must be O(1).
    Deterministic guard: an alarm kills the element-by-element walk (minutes at 1e9), while
    the constant-time path returns in microseconds. Not a wall-clock micro-benchmark."""

    import signal

    def _timeout(_signum, _frame):
        raise TimeoutError("range validation did not return promptly — element walk is back")

    previous = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(15)
    try:
        assert_byte_safe({"r": range(1_000_000_000)}, mode="prompt")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_byte_safety_allows_explicit_value_types_and_refs():
    assert_byte_safe(
        {
            "when": datetime(2026, 7, 7, 12, 0, 0),
            "amount": Decimal("1.25"),
            "id": UUID("123e4567-e89b-12d3-a456-426614174000"),
            "path": Path("frames/1.png"),
            "ref": EvidenceRef(ref_id="frame-1", role="frame", uri="evidence://frame-1"),
        },
        mode="prompt",
    )


def test_byte_safety_numpy_scalar_passes_without_allowing_ndarray():
    pytest.importorskip("numpy")
    import numpy as np

    assert_byte_safe(np.float64(0.9), mode="prompt")
    with pytest.raises(ValueError, match="unsupported"):
        assert_byte_safe(np.array([1, 2, 3]), mode="prompt")


def test_data_uri_detection_is_anchored_fast_and_prompt_only():
    assert is_transport_data_uri("data:image/png;base64,AAAA")
    assert is_transport_data_uri("data:;base64,X")
    assert not is_transport_data_uri("see data:image/png;base64,AAAA in the page")

    adversarial = "data:x" + ";x" * 1000
    started = time.perf_counter()
    assert not is_transport_data_uri(adversarial)
    assert time.perf_counter() - started < 0.05

    with pytest.raises(ValueError, match="data URI"):
        assert_byte_safe("data:image/png;base64,AAAA", mode="prompt")
    assert_byte_safe("data:image/png;base64,AAAA", mode="persist")


def test_transport_data_uri_redaction_preserves_tool_arg_shape_without_raw_payload():
    payload = {
        "image_url": "data:image/png;base64,abcdef",
        "nested": [{"url": "data:;base64,XYZ"}],
    }

    redacted = redact_transport_data_uris(payload)

    assert redacted["image_url"] == "<data-uri redacted media_type=image/png chars=6>"
    assert redacted["nested"][0]["url"] == "<data-uri redacted media_type=unknown chars=3>"
    assert "abcdef" not in str(redacted)
    assert not is_transport_data_uri(redacted["image_url"])
    assert_byte_safe(redacted, mode="prompt")


def test_byte_safety_exact_builtin_containers_skip_impossible_inspection_and_eager_paths(monkeypatch):
    """D0606: valid exact dict/list/tuple data formats no error path and runs no image or
    instance-attribute probe that can never match those exact builtin types. A subclass keeps
    the full inspection. Counts come from the walker's own module-level helpers."""
    from collections import Counter

    from ai_workflow_engine import byte_safety

    calls = Counter()
    for name in ("_key_label", "_iter_instance_attributes", "_is_image_input"):
        original = getattr(byte_safety, name)

        def counted(*args, _name=name, _original=original, **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(byte_safety, name, counted)
    rows = [{"node_id": f"n{index}", "status": "completed", "attempts": 1, "artifact_ids": [f"a{index}"],
             "output_ref": {"digest": "0" * 64, "size": index}, "pair": (index, None)} for index in range(50)]
    history = {"node_results": rows, "usage": {"events": [{"total_tokens": index} for index in range(20)]},
               7: "non-str key", None: [1.5, True]}
    for mode in ("persist", "prompt"):
        assert_byte_safe(history, mode=mode, path="native_progress.snapshot")
    assert calls == Counter(), calls

    class Tagged(dict):
        pass

    assert_byte_safe({"wrapped": Tagged(ok=True)}, mode="persist")
    assert calls["_iter_instance_attributes"] >= 1 and calls["_is_image_input"] >= 1, calls


def test_byte_safety_refusals_and_valid_controls_keep_exact_messages():
    """D0606 equivalence table: exact exception text (not a regex) for nested refusals, and valid
    controls for non-str keys, cycles and repeated aliases, which the API does not refuse."""

    class TaggedList(list):
        pass

    class SlottedDict(dict):
        __slots__ = ("hidden",)

    class BytesField(BaseModel):
        raw: bytes = b"raw"

    class ComputedBytes(BaseModel):
        x: int = 1

        @computed_field
        @property
        def raw(self) -> bytes:
            return b"raw"

    class PrivateBytes(BaseModel):
        x: int = 1
        _raw: bytes = PrivateAttr(default=b"raw")

    tagged = TaggedList([1])
    tagged.hidden = b"raw"
    slotted = SlottedDict(a=1)
    slotted.hidden = b"raw"
    shared = [1, 2]
    bad_alias = [b"raw"]
    loop: list = []
    loop.append(loop)
    loop.append({"self": loop})
    uri = "data:image/png;base64,aGk="
    unsupported = ("state[0].o is unsupported prompt/checkpoint state type object; "
                   "emit JSON-like scalars, containers, or EvidenceRefs instead")
    refusals = [
        ({"a": [1, {"b": b"raw"}]}, "persist", "state", "state.a[1].b contains raw bytes"),
        ({"outer": {b"k": 1}}, "persist", "state", "state.outer.<key 0> contains raw bytes"),
        ([(1, bytearray(b"raw"))], "persist", "state", "state[0][1] contains raw bytes"),
        ({"m": memoryview(b"raw")}, "persist", "state", "state.m contains raw bytes"),
        ({1: b"raw"}, "persist", "state", "state.<value 0> contains raw bytes"),
        ({"a": 1, 2: [b"raw"]}, "persist", "state", "state.<value 1>[0] contains raw bytes"),
        ({"": b"raw"}, "persist", "state", "state.<value 0> contains raw bytes"),
        ({"k" * 100: b"raw"}, "persist", "state", "state." + "k" * 80 + " contains raw bytes"),
        ({"a": shared, "b": shared, "c": b"raw"}, "persist", "state", "state.c contains raw bytes"),
        ({"a": bad_alias, "b": bad_alias}, "persist", "state", "state.a[0] contains raw bytes"),
        ({"t": tagged}, "persist", "state", "state.t.hidden contains raw bytes"),
        ({"s": slotted}, "persist", "state", "state.s.hidden contains raw bytes"),
        ({"m": BytesField()}, "persist", "state", "state.m.raw contains raw bytes"),
        ([ComputedBytes()], "persist", "state", "state[0].raw contains raw bytes"),
        ({"p": PrivateBytes()}, "persist", "state", "state.p._raw contains raw bytes"),
        ({"it": iter([1])}, "persist", "state", "state.it is a non-replayable iterator/generator"),
        ([{"o": object()}], "persist", "state", unsupported),
        ({"img": [_image()]}, "persist", "state", "state.img[0] contains ImageInput transport payload"),
        ({"msgs": [{"text": uri}]}, "prompt", "state", "state.msgs[0].text contains data URI base64 media"),
        ({"a": [b"raw"]}, "persist", "native_progress.snapshot", "native_progress.snapshot.a[0] contains raw bytes"),
    ]
    for value, mode, root, expected in refusals:
        with pytest.raises(ValueError) as caught:
            assert_byte_safe(value, mode=mode, path=root)
        assert type(caught.value) is ValueError and str(caught.value) == expected, (expected, str(caught.value))

    valid = [
        ({1: "ok", None: [1, 2], (1, 2): {"x": 1}}, "prompt"),
        ({1: "ok", None: [1, 2], (1, 2): {"x": 1}}, "persist"),
        (loop, "persist"),
        (loop, "prompt"),
        ({"a": shared, "b": shared}, "persist"),
        ({"msgs": [{"text": uri}]}, "persist"),
    ]
    for value, mode in valid:
        assert_byte_safe(value, mode=mode)
