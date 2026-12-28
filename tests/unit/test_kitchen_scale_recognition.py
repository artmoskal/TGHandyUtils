"""The kitchen scale service against a stand-in ``claude`` that answers in the real shapes (Claude Code 2.1.358, 25 Dec 2026)."""

import asyncio
import io
import json
import logging
import os
import struct
import sys
import tempfile
import time

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import pytest

from ai_workflow_tools.cli_agents import allowance
from apps.kitchen_scale_recognition import app as recognise_app, recognise
from apps.kitchen_scale_recognition.app import OTHER_WAYS_TO_PAY, Settings, SettingsError, create_app
from apps.kitchen_scale_recognition.jpeg import without_metadata

pytestmark = pytest.mark.unit



def block(marker, body):
    return bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2) + body


JFIF = block(0xE0, b"JFIF\0\1\1\0\0\1\0\1\0\0")
PHOTO = b"\xff\xd8" + JFIF + block(0xDA, b"scan") + b"not a real picture" * 100 + b"\xff\xd9"
META = {"row": "1798473980_35.0g", "photo": "scale 1.jpg", "grams": 35.0,
        "earlier": [{"grams": 120.0, "parts": [["Tomatoes", 100]]}, {"grams": 5.0, "parts": []},
                    {"grams": 40.0, "parts": [["Rice", 80], ["", 20]]}]}

CLAUDE = """#!%s
import base64, json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
kind = "run" if "DISABLE_UPDATES" in os.environ else "allowance"  # only a locked run sets it
call = {"kind": kind, "argv": sys.argv[1:], "start": time.time(), "said": sys.stdin.read(), "photos": []}
if "--input-format" in sys.argv:
    *photos, text = json.loads(call["said"])["message"]["content"]
    call.update(said=text["text"], photos=[base64.b64decode(p["source"]["data"]).hex() for p in photos])
number = sum(json.loads(line)["kind"] == kind for line in open(here / "calls.jsonl"))
if kind == "run":
    time.sleep(plan["sleep"])
call["end"] = time.time()
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(call) + "\\n")
answers = plan[kind]
if kind == "run":
    print(json.dumps(plan["init"]), flush=True)
    if plan["event"]:
        print(json.dumps(plan["event"]), flush=True)
for line in answers[min(number, len(answers) - 1)]:
    print(json.dumps(line), flush=True)
sys.exit(plan["exit"])
""" % sys.executable

INIT = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "apiKeySource": "none"}


def allowance_answer(used):
    return [INIT, {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "seven_day", "isUsingOverage": False,
        "unifiedWindows": {"seven_day": {"utilization": used, "resetsAt": 4102444800, "status": "allowed"}}}}]


def result(text, **more):
    return [{"type": "result", "subtype": "success", "is_error": False, "result": text, "num_turns": 2,
             "total_cost_usd": 0.01, "usage": {"input_tokens": 10, "output_tokens": 5}, **more}]


def parts(*rows):
    return result(json.dumps({"parts": [{"name": n, "share": s, "sure": sure} for n, s, sure in rows]}))


NO_SIGN_IN = {"type": "assistant", "error": "authentication_failed", "message": {"content": []}}
REFUSED = [NO_SIGN_IN, *result("Failed to authenticate. API Error: 401 OAuth access token is invalid.", is_error=True,
                               api_error_status=401, api_error_type="authentication_error")]
NOT_SIGNED_IN = [NO_SIGN_IN, *result("Not logged in \u00b7 Please run /login", is_error=True)]


@pytest.fixture
async def scale(tmp_path, monkeypatch):
    """``ask(...)`` posts a photo to the service; ``plan(...)`` sets what the stand-in answers."""

    folder, scratch = tmp_path / "bin", tmp_path / "scratch"
    folder.mkdir(), scratch.mkdir()
    (folder / "claude").write_text(CLAUDE)
    (folder / "claude").chmod(0o755)
    (folder / "calls.jsonl").touch()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    for name in OTHER_WAYS_TO_PAY["claude-p"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(allowance, "_KEPT", {})
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    class Scale:
        left = scratch

        def plan(self, *run, allowance=None, sleep=0, exit=0, init=INIT, event=allowance_answer(0.5)[1]):
            (folder / "plan.json").write_text(json.dumps({
                "run": run, "allowance": [allowance or allowance_answer(0.5)], "sleep": sleep, "exit": exit,
                "init": init, "event": None if exit else event}))

        def calls(self, kind="run"):
            calls = [json.loads(line) for line in (folder / "calls.jsonl").read_text().splitlines()]
            return [call for call in calls if call["kind"] == kind]

        async def post(self, path, body=None, key="right", photo=PHOTO, photos=None, **fields):
            """One of the readings without ``meta``; ``body`` is sent instead of a photo."""
            form = body
            if body is None:
                form = aiohttp.FormData({"note": "no file", **fields})
                for photo in [photo] if photos is None else photos:
                    if photo is None:
                        continue
                    form.add_field("photo", photo, filename="x.jpg", content_type="image/jpeg")
            async with client.post(path, data=form, headers={"Authorization": f"Bearer {key}"}) as said:
                return said.status, await said.json()

        async def ask(self, key="right", photo=PHOTO, meta=None):
            form = aiohttp.FormData()
            if photo is not None:
                form.add_field("photo", photo, filename="x.jpg", content_type="image/jpeg")
            form.add_field("meta", meta if isinstance(meta, str) else json.dumps(meta or META))
            async with client.post("/recognise", data=form, headers={"Authorization": f"Bearer {key}"}) as said:
                return said.status, await said.json()

    async with TestClient(TestServer(create_app(Settings.read({"KITCHEN_SCALE_KEY": "right"})))) as client:
        yield Scale()


ECHO = {"row": "1798473980_35.0g", "photo": "scale 1.jpg"}


async def test_one_ingredient(scale, caplog):
    scale.plan(parts(("Sugar", 100, False)))
    with caplog.at_level(logging.INFO, logger="kitchen_scale_recognition"):
        assert await scale.ask() == (200, {**ECHO, "state": "ok", "parts": [["Sugar", 100, False]]})
    call, = scale.calls()
    assert call["photos"] == [PHOTO.hex()]
    assert "Newest addition: 35 g" in call["said"] and "Tomatoes" in call["said"] and "not named" in call["said"]
    assert '{"name": "not recognised", "share": 20.0}' in call["said"]
    argv = " ".join(call["argv"])
    assert "--no-session-persistence" in argv and "--model sonnet" in argv
    assert "--tools  --safe-mode" in argv and "--allowedTools" not in argv  # no tools at all
    line, = [r.getMessage() for r in caplog.records if r.name == "kitchen_scale_recognition"]
    assert line.startswith("row='1798473980_35.0g' state=ok reason=- duration=")
    assert list(scale.left.iterdir()) == []


async def test_a_salad_adds_up_to_100(scale):
    scale.plan(parts(("Lettuce", 33.3, True), ("Tomatoes", 33.3, True), ("", 33.3, True)))
    _, said = await scale.ask()
    # The point lost in rounding goes to the upper of the equal largest; what has no name is never "sure".
    assert said["parts"] == [["Lettuce", 34, True], ["Tomatoes", 33, True], ["", 33, False]]


async def test_more_than_six_parts_become_five_and_other(scale):
    scale.plan(parts(("A", 5, True), ("B", 30, True), ("C", 20, True), ("D", 5, True), ("E", 15, True),
                     ("F", 15, True), ("G" * 60, 10, True)))
    _, said = await scale.ask()
    assert said["parts"] == [["B", 30, True], ["C", 20, True], ["E", 15, True], ["F", 15, True],
                             ["G" * 40, 10, True], ["Other", 10, False]]


@pytest.mark.parametrize("rows", [
    (), (("", 100, False),), (("Salt", 0, False),),
    tuple(("", share, False) for share in (25, 20, 15, 15, 10, 10, 5)),  # seven: "Other" must not count as a name
])
async def test_nothing_named_is_unknown(scale, rows):
    scale.plan(parts(*rows))
    assert await scale.ask() == (200, {**ECHO, "state": "unknown", "parts": []})


async def test_a_bad_answer_is_asked_again_once_with_the_photo(scale):
    scale.plan(result("It looks like sugar."), parts(("Sugar", 100, True)))
    _, said = await scale.ask()
    assert said["state"] == "ok"
    assert [call["photos"] for call in scale.calls()] == [[PHOTO.hex()]] * 2

    scale.plan(result("It looks like sugar."))
    assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": "model"})
    assert len(scale.calls()) == 4


async def test_no_allowance_left(scale):
    scale.plan(parts(("Sugar", 100, True)), allowance=allowance_answer(0.98))
    assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": "allowance"})
    assert scale.calls() == []


@pytest.mark.parametrize("refusal", [REFUSED, NOT_SIGNED_IN])
async def test_a_refused_sign_in(scale, refusal):
    # The allowance check meets the refusal first, and reports only that it got no answer.
    scale.plan(refusal, allowance=[INIT, *refusal], exit=1)
    assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": "signin"})
    assert [call["photos"] for call in scale.calls()] == [[]]

    # Refused later, while an allowance reading is still kept.
    scale.plan(parts(("Sugar", 100, True)))
    assert (await scale.ask())[1]["state"] == "ok"
    scale.plan(refusal, exit=1)
    assert (await scale.ask())[1]["reason"] == "signin"


async def test_an_allowance_that_cannot_be_read(scale):
    scale.plan(result("ok"), allowance=[INIT, *result("ok")])
    assert (await scale.ask())[1]["reason"] == "allowance"


async def test_another_error_of_claude(scale):
    scale.plan(result("API Error: 529 Overloaded", is_error=True, api_error_status=529), exit=1)
    assert (await scale.ask())[1]["reason"] == "model"


@pytest.mark.parametrize("wrong, reason", [
    ({"init": {**INIT, "tools": ["Read"]}}, "model"),
    ({"init": {**INIT, "apiKeySource": "ANTHROPIC_API_KEY"}}, "model"),
    ({"event": None}, "allowance"),  # it does not say whether it is paid overage
    ({"event": {"type": "rate_limit_event", "rate_limit_info": {"isUsingOverage": True}}}, "allowance"),
])
async def test_a_run_that_is_not_what_we_asked_for_gives_no_answer(scale, wrong, reason):
    scale.plan(parts(("Sugar", 100, True)), **wrong)
    assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": reason})


@pytest.mark.parametrize("event", [
    allowance_answer(0.98)[1],
    {"type": "rate_limit_event", "rate_limit_info": {
        **allowance_answer(0.5)[1]["rate_limit_info"], "isUsingOverage": True}},
])
async def test_what_a_run_says_about_the_allowance_stops_the_next_one(scale, event):
    scale.plan(result("no JSON"), event=event)  # without the stop this would be asked again
    for _ in range(2):  # the second photo does not reach Claude at all
        assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": "allowance"})
        assert len(scale.calls()) == 1 and len(scale.calls("allowance")) == 1


async def test_a_photo_that_waits_is_not_read_into_memory(scale):
    scale.plan(named("Banana"), sleep=0.5)
    recogniser, clock = recognise.Recogniser("claude-p", "sonnet"), asyncio.get_running_loop().time
    first, second = io.BytesIO(PHOTO), io.BytesIO(PHOTO)
    running = [asyncio.create_task(recogniser.name([photo], "", clock())) for photo in (first, second)]
    while not first.tell():
        await asyncio.sleep(0.01)
    assert second.tell() == 0
    assert [said["state"] for said in await asyncio.gather(*running)] == ["ok", "ok"]
    assert [call["photos"] for call in scale.calls()] == [[PHOTO.hex()]] * 2


async def test_the_time_limit(scale, monkeypatch):
    monkeypatch.setattr(recognise, "ANSWER_LIMIT_S", 1.5)
    scale.plan(parts(("Sugar", 100, True)), sleep=30)
    started = time.monotonic()
    assert await scale.ask() == (200, {**ECHO, "state": "failed", "reason": "timeout"})
    assert time.monotonic() - started < 10
    assert list(scale.left.iterdir()) == []


async def test_a_second_photo_waits(scale):
    scale.plan(parts(("Sugar", 100, True)), sleep=0.5)
    answers = await asyncio.gather(scale.ask(), scale.ask(meta={**META, "row": "second"}))
    assert {said["row"] for _, said in answers} == {ECHO["row"], "second"}
    first, second = scale.calls()
    assert second["start"] >= first["end"]


async def test_waiting_in_line_counts_towards_the_limit(scale, monkeypatch):
    monkeypatch.setattr(recognise, "ANSWER_LIMIT_S", 2.0)
    scale.plan(parts(("Sugar", 100, True)), sleep=30)
    first = asyncio.create_task(scale.ask())
    await asyncio.sleep(1)
    monkeypatch.setattr(recognise, "ANSWER_LIMIT_S", 0.5)
    started = time.monotonic()
    second = await scale.ask(meta={**META, "row": "second"})
    assert time.monotonic() - started < 0.9 and not first.done()
    assert second == (200, {**ECHO, "row": "second", "state": "failed", "reason": "timeout"})
    assert (await first)[1]["reason"] == "timeout"
    assert len(scale.calls("allowance")) == 1  # the second never reached Claude

    scale.plan(parts(("Sugar", 100, True)))  # and the line is free again
    monkeypatch.setattr(recognise, "ANSWER_LIMIT_S", 20.0)
    assert (await scale.ask())[1]["state"] == "ok"


async def test_what_the_caller_got_wrong(scale):
    scale.plan(parts(("Sugar", 100, True)))
    assert (await scale.ask(key="wrong"))[0] == 401
    assert (await scale.ask(photo=None))[0] == 400
    assert (await scale.ask(meta="{}"))[0] == 400
    assert (await scale.ask(meta="not JSON"))[0] == 400
    for photo in (b"\x89PNG\r\n", PHOTO[:-2], PHOTO + b"\0", b"\xff\xd9"):  # another format, cut, trailing junk, no start
        status, said = await scale.ask(photo=photo)
        assert (status, said["row"]) == (415, ECHO["row"])
    assert scale.calls() == [] and scale.calls("allowance") == []


async def test_a_photo_of_several_megabytes(scale):
    scale.plan(parts(("Sugar", 100, True)))
    for size in (5_000_000, recognise_app.MAX_REQUEST_BYTES - 10_000):  # the largest that the service takes
        big = PHOTO[:-2] + bytes(size - len(PHOTO)) + PHOTO[-2:]
        assert (await scale.ask(photo=big))[1]["state"] == "ok"
        assert scale.calls()[-1]["photos"] == [big.hex()]
    assert list(scale.left.iterdir()) == []


def row(nutrient, value, unit="g", *, sure=True, name="", less_than=False):
    return {"nutrient": nutrient, "name": name, "value": value, "unit": unit, "sure": sure,
            "less_than": less_than}


def amount(value, unit, sure=True, **count):
    return {"value": value, "unit": unit, "sure": sure, **count}


BISCUITS = [row("energy", 1870, "kJ"), row("energy", 445, "kcal"), row("fat", 15), row("saturated_fat", 1.5),
            row("carbohydrates", 66), row("sugars", 20), row("fiber", 7), row("proteins", 8), row("salt", 0.9)]
RICE = {"known": True, "per": "g", "energy_kcal": 130, "fat": 0.3, "saturated_fat": 0.1, "carbohydrates": 28,
        "sugars": 0.1, "fiber": 0.4, "proteins": 2.7, "salt": 0.01, "confidence": "high"}


def label(rows=BISCUITS, **more):
    return result(json.dumps({"readable": True, "per_100_unit": "g", "serving": None, "column": "per_100", "fiber_included": False, "prepared_as": "", "rows": rows, "product": "Oat biscuits",
                              "confidence": "high", **more}))


def named(name, *also, sure=True):
    return result(json.dumps({"name": name, "sure": sure, "also": also}))


def seen(**what):
    """What Claude says about a photo; ``label`` and ``food`` take the answers that ``label()`` and ``named()`` make."""
    what = {key: json.loads(value[0]["result"]) if key in ("label", "food") else value for key, value in what.items()}
    return result(json.dumps({"barcode_seen": bool(what.get("barcode_digits")), "barcode_digits": None, "label": None, "food": None,
                              "packed": True, "net_quantity": None, "units": None, "serving": None, "portion_grams": None,
                              **what}))


def more_seen(**what):
    """The same for several photos, or when the ingredients are asked for."""
    return seen(**{"other_barcodes": [], "conflict": False, "ingredients": [], **what})


NAME_JSON = json.dumps({"name": "Cooked white rice"})
READINGS = [("/label", None, label()), ("/name", None, named("Banana")), ("/photo", None, seen(food=named("Banana"))),
            ("/estimate", NAME_JSON, result(json.dumps(RICE)))]


async def test_a_label_as_printed(scale, caplog):
    scale.plan(label([*BISCUITS, row("vitamin-c", 12, "mg", name="Ascorbic acid"), row("other", 3, "mg", name="Lutein", sure=False),
                      row("sodium", 360, "mg"), row("salt", 900, "mg")]))
    with caplog.at_level(logging.INFO, logger="kitchen_scale_recognition"):
        status, said = await scale.post("/label")
    assert status == 200
    assert said.pop("values") == {
        key: {"value": value, "sure": True} for key, value in {
            "energy_kj": 1870, "energy_kcal": 445, "fat": 15, "saturated_fat": 1.5, "carbohydrates": 66, "sugars": 20,
            "fiber": 7, "proteins": 8, "salt": 0.9, "sodium": 0.36}.items()}
    assert said == {"state": "ok", "basis": "100 g", "as": "", "confidence": "high", "derived_from_serving": False,
                    "fiber_included": False, "serving": None, "name": "Oat biscuits", "other": [{"name": "vitamin-c", "value": 12, "unit": "mg", "sure": True},
                                                      {"name": "Lutein", "value": 3, "unit": "mg", "sure": False}]}
    call, = scale.calls()
    assert call["photos"] == [PHOTO.hex()] and "You copy the nutrition table" in call["said"]
    assert "--no-session-persistence" in call["argv"] and "sonnet" in call["argv"]
    line, = [r.getMessage() for r in caplog.records if r.name == "kitchen_scale_recognition"]
    assert line.startswith("label state=ok reason=- duration=")


async def test_a_label_with_values_per_serving_only(scale):
    rows = [row("energy", 90, "kcal"), row("fat", 3), row("sodium", 50, "mg"), row("iron", 1.5, "mg"), row("proteins", None)]
    serving = dict(column="per_serving", per_100_unit=None, serving=amount(3, "cl", count=None), prepared_as="prepared")
    scale.plan(label(rows, **serving))
    _, said = await scale.post("/label")
    assert (said["basis"], said["as"], said["derived_from_serving"], said["confidence"]) == ("100 ml", "prepared", True, "high")
    assert said["values"] == {"energy_kcal": {"value": 300, "sure": True}, "fat": {"value": 10, "sure": True},
                              "sodium": {"value": 0.1667, "sure": True}}
    assert said["other"] == [{"name": "iron", "value": 5, "unit": "mg", "sure": True}]
    assert said["serving"] == amount(30, "ml", count=None)

    scale.plan(label(rows, **{**serving, "serving": amount(30, "ml", False, count=None)}))
    _, said = await scale.post("/label")
    assert not any(value["sure"] for value in said["values"].values()) and said["confidence"] == "medium"

    # A printed column per 100 is used as it is, whatever the serving says.
    scale.plan(label([row("fat", 11)], **{**serving, "column": "per_100", "per_100_unit": "g"}))
    _, said = await scale.post("/label")
    assert said["values"] == {"fat": {"value": 11, "sure": True}}
    assert (said["basis"], said["derived_from_serving"]) == ("100 g", False)


@pytest.mark.parametrize("what", [
    {"readable": False}, {"rows": []}, {"rows": [row("fat", None)]},
    {"per_100_unit": None}, {"per_100_unit": None, "serving": amount(30, "ml", count=4)},
    {"column": "per_serving"}, {"column": "per_serving", "serving": amount(0, "g", count=4)},
])
async def test_an_unreadable_label_has_no_values(scale, what):
    scale.plan(label(**what))
    assert await scale.post("/label") == (200, {"state": "unreadable"})


@pytest.mark.parametrize("changed, confidence", [
    ([], "high"),
    ([row("salt", 0.9, sure=False)], "medium"),
    ([row("salt", 15, "%")], "medium"),
    ([row("sugars", 67)], "low"),
    ([row("saturated_fat", 15.1)], "low"),
    ([row("energy", 1070, "kJ")], "low"),
    ([row("energy", 245, "kcal"), row("energy", 1025, "kJ")], "low"),  # the two agree, the rest does not
    ([row("fat", 1.5)], "low"),
])
async def test_what_lowers_the_confidence(scale, changed, confidence):
    given = {(one["nutrient"], one["unit"] == "kJ"): one for one in [*BISCUITS, *changed]}
    scale.plan(label(list(given.values())))
    assert (await scale.post("/label"))[1]["confidence"] == confidence
    scale.plan(label(list(given.values()), confidence="low"))  # our checks never raise it
    assert (await scale.post("/label"))[1]["confidence"] == "low"


ZERO_DRINK = [row("energy", 27, "kJ"), row("energy", 6, "kcal"), row("fat", 0.5, less_than=True), row("saturated_fat", 0.1, less_than=True),
              row("carbohydrates", 1.6), row("sugars", 1.2), row("proteins", 0.5, less_than=True), row("salt", 0.01)]


async def test_a_value_printed_as_less_than(scale):
    scale.plan(label([*ZERO_DRINK, row("vitamin-c", 2, "mg", less_than=True), row("fiber", 0, sure=False)], confidence="medium"))
    _, said = await scale.post("/label")
    assert {key for key, value in said["values"].items() if value.get("less_than") is True} == {"fat", "saturated_fat", "proteins"}
    assert said["values"]["fat"] == {"value": 0.5, "sure": True, "less_than": True}
    assert said["values"]["salt"] == {"value": 0.01, "sure": True} and said["values"]["fiber"] == {"value": 0, "sure": False}
    assert said["other"] == [{"name": "vitamin-c", "value": 2, "unit": "mg", "sure": True, "less_than": True}]

    scale.plan(label([row("fat", 0.5, less_than=True)], column="per_serving", per_100_unit=None, serving=amount(250, "ml", count=6)))
    assert (await scale.post("/label"))[1]["values"] == {"fat": {"value": 0.2, "sure": True, "less_than": True}}


@pytest.mark.parametrize("rows, confidence", [
    (ZERO_DRINK, "high"),
    ([row("energy", 0, "kcal"), row("fat", 5, less_than=True), row("carbohydrates", 0), row("proteins", 0)], "high"),  # 45 kcal if it were 5
    ([row("energy", 0, "kcal"), row("fat", 5), row("carbohydrates", 0), row("proteins", 0)], "low"),
    ([row("energy", 90, "kcal"), row("fat", 5, less_than=True), row("carbohydrates", 5), row("proteins", 5)], "high"),
    ([row("energy", 190, "kcal"), row("fat", 5, less_than=True), row("carbohydrates", 5), row("proteins", 5)], "low"),  # too much, even with 5
    ([row("energy", 20, "kcal", less_than=True), row("energy", 0, "kJ")], "high"),
    ([row("energy", 20, "kcal", less_than=True), row("energy", 400, "kJ")], "low"),
    ([row("energy", 0, "kcal"), row("fat", 5, less_than=True), row("carbohydrates", 7), row("proteins", 0)], "low"),  # 28 to 73 kcal
    ([row("fat", 0), row("saturated_fat", 0.1, less_than=True)], "high"),
    ([row("fat", 0.5, less_than=True), row("saturated_fat", 1)], "low"),
    ([row("fat", 0.5, less_than=True), row("fat", 0.5)], "low"),  # read twice, differently
])
async def test_less_than_counts_as_anything_from_nothing_to_its_number(scale, rows, confidence):
    scale.plan(label(rows))
    assert (await scale.post("/label"))[1]["confidence"] == confidence


async def test_carbohydrates_that_include_the_fiber(scale):
    scale.plan(label(fiber_included=True))
    _, said = await scale.post("/label")
    assert said["fiber_included"] is True and said["values"]["carbohydrates"]["value"] == 66  # copied, nothing taken off
    scale.plan(label([one for one in BISCUITS if one["nutrient"] != "fiber"], fiber_included=True))
    assert (await scale.post("/label"))[1]["fiber_included"] is False


async def test_energy_from_fiber_is_no_contradiction(scale):
    husk = {"energy_kcal": 200, "proteins": 2, "carbohydrates": 2, "fat": 1, "fiber": 85}  # psyllium: 170 kcal are fiber
    scale.plan(result(json.dumps({**RICE, **husk})))
    assert (await scale.post("/estimate", NAME_JSON))[1]["confidence"] == "high"
    rows = [row("energy", 200, "kcal"), *(row(key, value) for key, value in husk.items() if key != "energy_kcal")]
    scale.plan(label(rows))
    assert (await scale.post("/label"))[1]["confidence"] == "high"
    scale.plan(label(rows[:-1]))  # without the fiber the energy has no source
    assert (await scale.post("/label"))[1]["confidence"] == "low"


@pytest.mark.parametrize("salts", [(0.9, 9), (9, 0.9)])
async def test_a_value_read_twice_differently_is_not_sure(scale, salts):
    scale.plan(label([row("fat", 15), *(row("salt", salt) for salt in salts)]))
    _, said = await scale.post("/label")
    assert said["values"] == {"fat": {"value": 15, "sure": True}, "salt": {"value": salts[0], "sure": False}}
    assert said["confidence"] == "low"


async def test_one_food_by_name(scale):
    scale.plan(named(" Banana ", "banana", "", "Plantain", "Mango", "Melon"))
    assert await scale.post("/name") == (200, {"state": "ok", "name": "Banana", "sure": True, "also": ["Plantain", "Mango"]})
    call, = scale.calls()
    assert call["photos"] == [PHOTO.hex()] and "You name the one food" in call["said"]
    scale.plan(named("", "Mango"))
    assert await scale.post("/name") == (200, {"state": "unknown"})


async def test_a_long_name_comes_back_whole_and_fits_an_estimate(scale):
    dish, longest = "Salt cod with scrambled eggs and fried potatoes", "x" * 100
    scale.plan(seen(food=named(dish, longest + "y"), label=label(product=longest + "y")))
    _, said = await scale.post("/photo")
    assert (said["food"]["name"], said["food"]["also"], said["label"]["name"]) == (dish, [longest], longest)
    for name in (dish, longest):
        scale.plan(named(name))
        assert (await scale.post("/name"))[1]["name"] == name
        scale.plan(result(json.dumps(RICE)))
        assert (await scale.post("/estimate", json.dumps({"name": name})))[1]["state"] == "ok"


async def test_a_pack_with_everything_on_it(scale, caplog):
    scale.plan(label())
    _, as_label = await scale.post("/label")
    scale.plan(named("Oat biscuits", "Cookies"))
    _, as_name = await scale.post("/name")

    scale.plan(seen(barcode_digits="4 006381 333931 >", label=label(), food=named("Oat biscuits", "Cookies"),
                    net_quantity={"value": 0.5, "unit": "kg", "sure": True},
                    units={"count": 4, "value": 125, "unit": "g", "sure": False}, portion_grams=300))
    with caplog.at_level(logging.INFO, logger="kitchen_scale_recognition"):
        said = await scale.post("/photo")
    assert said == (200, {
        "state": "ok", "kinds": ["barcode", "label", "food"], "barcode": "4006381333931", "barcode_seen": True,
        "label": as_label, "food": as_name, "net_quantity": {"value": 500, "unit": "g", "sure": True},
        "units": {"count": 4, "value": 125, "unit": "g", "sure": False}, "serving": None, "portion_grams": None})  # a pack is no portion
    call = scale.calls()[-1]
    assert call["photos"] == [PHOTO.hex()] and "{label_rules}" not in call["said"]
    for rule in ("A decimal comma is a decimal point.", "No brand, variety, amount or comment."):  # those of /label and /name
        assert rule in call["said"]
    *_, line = [r.getMessage() for r in caplog.records if r.name == "kitchen_scale_recognition"]
    assert line.startswith("photo state=ok reason=- duration=") and "Oat" not in line and "4006" not in line


async def test_units_are_not_multiplied(scale):
    scale.plan(seen(food=named("Milk"), units={"count": 4, "value": 25, "unit": "cl", "sure": True}))
    _, said = await scale.post("/photo")
    assert said["net_quantity"] is None and said["units"] == {"count": 4, "value": 250, "unit": "ml", "sure": True}


async def test_a_serving_is_no_unit(scale):
    printed = amount(25, "cl", count=4)
    scale.plan(seen(food=named("Soup"), serving=printed, net_quantity=amount(1, "l")))  # "4 portions of 250 ml", no table in the photo
    _, said = await scale.post("/photo")
    assert (said["units"], said["serving"], said["net_quantity"]) == (None, amount(250, "ml", count=4), amount(1000, "ml"))
    assert "Servings or portions are never units" in scale.calls()[-1]["said"]

    for table, pack, one in ((printed, None, amount(250, "ml", count=4)), (None, printed, amount(250, "ml", count=4)),
                             (amount(200, "ml", False, count=2.5), printed, amount(200, "ml", False, count=2.5)),
                             (amount(200, "ml", count=0), None, amount(200, "ml", count=None)),
                             # The number of servings is printed only on the pack: kept for the same size, never for another.
                             (amount(250, "ml", count=None), printed, amount(250, "ml", count=4)),
                             (amount(250, "ml", count=None), {**printed, "sure": False}, amount(250, "ml", False, count=4)),
                             (amount(250, "ml", count=None), amount(250, "ml", False, count=None), amount(250, "ml", count=None)),
                             (amount(200, "ml", count=None), printed, amount(200, "ml", count=None)),
                             (amount(250, "g", count=None), printed, amount(250, "g", count=None))):
        scale.plan(seen(label=label(serving=table), serving=pack, units={"count": 2, **amount(500, "ml")}))
        _, said = await scale.post("/photo")
        assert said["serving"] == said["label"]["serving"] == one and said["units"] == {"count": 2, **amount(500, "ml")}


async def test_the_serving_is_always_said_with_ok(scale):
    for answer, whole, part in ((seen(barcode_digits="96385074"), {"serving": None}, None),
                                (seen(label=label()), {"serving": None}, {"serving": None}),
                                (seen(label=label(readable=False)), {"serving": None}, {}),
                                (seen(), {}, None)):
        scale.plan(answer)
        _, said = await scale.post("/photo")
        assert {key: said[key] for key in said if key == "serving"} == whole and (said["state"] == "ok") == bool(whole)
        table = said.get("label")
        assert (table and {key: table[key] for key in table if key == "serving"}) == part
    for answer, expected in ((label(), {"serving": None}), (label(readable=False), {})):
        scale.plan(answer)
        _, said = await scale.post("/label")
        assert {key: said[key] for key in said if key == "serving"} == expected


async def test_a_food_without_a_pack_has_a_portion(scale):
    scale.plan(seen(food=named("Banana"), packed=False, portion_grams=118.4))
    assert await scale.post("/photo") == (200, {
        "state": "ok", "kinds": ["food"], "barcode": None, "barcode_seen": False, "label": None,
        "food": {"state": "ok", "name": "Banana", "sure": True, "also": []}, "net_quantity": None, "units": None,
        "serving": None, "portion_grams": {"value": 118, "sure": False}})


@pytest.mark.parametrize("printed, digits", [
    ("4006381333931", "4006381333931"), ("96385074", "96385074"), ("0 36000 29145 2", "036000291452"),
    ("4006381333932", None), ("400638133393", None), ("00000000", None), ("", None), (None, None),
    ("40063813339?31", None), ("?036000291452", None),  # a digit that was not read is never dropped to make the rest fit
])
async def test_only_digits_with_a_right_check_digit(scale, printed, digits):
    scale.plan(seen(barcode_seen=True, barcode_digits=printed))
    _, said = await scale.post("/photo")
    assert (said["kinds"], said["barcode"], said["barcode_seen"]) == (["barcode"], digits, True)


OTHER_PHOTO = PHOTO.replace(b"not a real", b"another   ")


@pytest.mark.parametrize("path, good", [("/name", named("Banana")), ("/photo", seen(food=named("Banana")))])
async def test_several_photos_and_words_of_one_food(scale, caplog, path, good):
    with_place = PHOTO.replace(JFIF, JFIF + exif(PLACE))
    said = "домашній, \"no dressing\"\n{more} }"
    scale.plan(good)
    with caplog.at_level(logging.INFO, logger="kitchen_scale_recognition"):
        plain, blank = await scale.post(path), await scale.post(path, words=" \n ")
        scale.plan(good if path == "/name" else more_seen(food=named("Banana")))
        with_words = await scale.post(path, words=f" {said} ")
        both = await scale.post(path, photos=[with_place, OTHER_PHOTO, PHOTO, PHOTO], words=said)
    assert plain == blank and with_words == both and plain[1]["state"] == "ok"
    assert both[1] == {**plain[1], **({"conflict": False} if path == "/photo" else {})}

    plain, blank, with_words, both = scale.calls()
    assert plain["said"] == blank["said"]  # who sends none of it asks as before
    for new in ("What the person who eats", "There is no photo", "photos all show ONE", "{more}", "ingredients", "other_barcodes", "conflict"):
        assert new not in plain["said"]
    for call in (with_words, both):
        assert f"\n{json.dumps(said, ensure_ascii=False)}\n" in call["said"]
    assert "photos all show" not in with_words["said"] and "The 4 photos all show ONE food" in both["said"]
    assert both["photos"] == [photo.hex() for photo in (PHOTO, OTHER_PHOTO, PHOTO, PHOTO)]  # in order, without metadata
    assert "домашній" not in caplog.text and list(scale.left.iterdir()) == []


async def test_wrong_photos_words_or_ingredients(scale):
    scale.plan(named("Banana"))
    for path in ("/name", "/photo"):
        for wrong in ({"photos": []}, {"photos": [PHOTO] * 5}, {"words": "x" * 1001}):
            status, said = await scale.post(path, **wrong)
            assert status == 400 and "x" * 20 not in said["error"]
        for photos in ([PHOTO, PHOTO[:-2]], [PHOTO, b"\xff\xd8\xff" + b"no blocks" + b"\xff\xd9"]):  # one bad photo is enough
            assert await scale.post(path, photos=photos) == (415, {"error": "the photo is not a JPEG"})
    assert (await scale.post("/photo", ingredients="yes"))[0] == (await scale.post("/name", photos=[], words="eggs"))[0] == 400
    assert scale.calls() == []


async def test_words_without_a_photo(scale):
    told = "два варених яйця"
    scale.plan(more_seen(food=named("Boiled eggs"), portion_grams=100, packed=True, barcode_digits="96385074", label=label(),
                         net_quantity=amount(1, "kg"), serving=amount(1, "g", count=None)))  # Claude cannot have read these anywhere
    assert await scale.post("/photo", photos=[], words=told) == (200, {
        "state": "ok", "kinds": ["food"], "barcode": None, "barcode_seen": False, "label": None,
        "food": {"state": "ok", "name": "Boiled eggs", "sure": True, "also": []}, "net_quantity": None, "units": None,
        "serving": None, "portion_grams": {"value": 100, "sure": False}, "conflict": False})
    call, = scale.calls()
    assert call["photos"] == [] and "There is no photo this time" in call["said"] and told in call["said"]
    scale.plan(more_seen(food=named("Rice with egg"), ingredients=[ingredient("Rice", 100), ingredient("Egg", 50)]))
    _, said = await scale.post("/photo", photos=[], words="rice and an egg", ingredients="1")
    assert [(one["name"], one["seen"]) for one in said["ingredients"]] == [("Rice", False), ("Egg", False)]
    scale.plan(more_seen(barcode_digits="4006381333931", other_barcodes=["96385074"]))
    assert await scale.post("/photo", photos=[], words="hello") == (200, {"state": "unreadable"})


async def test_photos_of_two_things(scale):
    scale.plan(more_seen(food=named("Banana"), conflict=True))
    _, said = await scale.post("/photo", photos=[PHOTO, OTHER_PHOTO])
    assert said["conflict"] is True and said["food"]["sure"] is False

    one, two = "4006381333931", "96385074"
    for printed, others, code, conflict in ((one, [], one, False), (one, [two], None, True), (None, [two, one], None, True),
                                            (one, ["4 006381 333931", "40063813", "?"], one, False),
                                            (None, [one], one, False), ("4006381333932", ["?", one, one], one, False),
                                            ("036000291452", ["0036000291452"], "036000291452", False)):  # UPC-A and the same as EAN-13
        scale.plan(more_seen(barcode_seen=printed is not None, barcode_digits=printed, other_barcodes=others))
        _, said = await scale.post("/photo", photos=[PHOTO, OTHER_PHOTO])
        assert (said["barcode"], said["conflict"]) == (code, conflict)
        assert "ingredients" not in said


def ingredient(name, grams, *also, seen=True):
    return {"name": name, "also": also, "grams": grams, "seen": seen, "energy_kcal": 130, "fat": 0.3, "carbohydrates": 28,
            "sugars": None, "fiber": 0.4, "proteins": 2.7, "salt": 0.01}


async def test_the_ingredients_of_a_dish(scale):
    dish = [ingredient("Olive oil", 1.5, seen=False), ingredient(" Cooked white rice ", 200, "cooked white rice", "Boiled rice"),
            ingredient("Raw tomato", 100), ingredient("", 50), ingredient("Salt", 0), ingredient("Parsley", 0.1)]
    scale.plan(more_seen(food=named("Rice with tomato"), packed=False, portion_grams=300, ingredients=dish))
    _, said = await scale.post("/photo", ingredients="1")
    values = {"energy_kcal": {"value": 130}, "fat": {"value": 0.3}, "carbohydrates": {"value": 28}, "fiber": {"value": 0.4},
              "proteins": {"value": 2.7}, "salt": {"value": 0.01}}
    assert said["ingredients"] == [
        {"name": "Cooked white rice", "also": ["Boiled rice"], "share": 66.3, "seen": True, "values": values},
        {"name": "Raw tomato", "also": [], "share": 33.2, "seen": True, "values": values},
        {"name": "Olive oil", "also": [], "share": 0.5, "seen": False, "values": values}]
    assert 'Rules for "ingredients"' in scale.calls()[-1]["said"]

    scale.plan(more_seen(food=named("Rice"), packed=False, ingredients=[ingredient(f"Food {n}", n) for n in range(1, 15)]))
    _, said = await scale.post("/photo", ingredients="1")
    assert len(said["ingredients"]) == 12 and round(sum(one["share"] for one in said["ingredients"]), 1) == 100

    for what in ({"food": named("Rice")}, {"food": None, "barcode_digits": "96385074", "packed": False},
                 {"food": named("Rice"), "packed": False, "ingredients": []}):  # a pack; no food; nothing listed
        what = {"ingredients": dish, **what}
        scale.plan(more_seen(**{key: value for key, value in what.items() if value is not None}))
        _, said = await scale.post("/photo", ingredients="1")
        assert said["state"] == "ok" and said["ingredients"] is None
    scale.plan(more_seen(ingredients=dish))
    assert await scale.post("/photo", ingredients="1") == (200, {"state": "unreadable"})


async def test_a_photo_that_shows_nothing_of_use(scale):
    for what in ({}, {"food": named("")}, {"net_quantity": {"value": 5, "unit": "g", "sure": True}}):
        scale.plan(seen(**what))
        assert await scale.post("/photo") == (200, {"state": "unreadable"})
    scale.plan(seen(label=label(readable=False)))  # a table is there, but its numbers cannot be read
    _, said = await scale.post("/photo")
    assert (said["state"], said["kinds"], said["label"]) == ("ok", ["label"], {"state": "unreadable"})


def exif(*entries, order=">"):
    head = {">": b"MM", "<": b"II"}[order] + struct.pack(order + "HIH", 42, 8, len(entries))
    return block(0xE1, b"Exif\0\0" + head + b"".join(struct.pack(order + "HHIHH", *entry, 0) for entry in entries) + b"GPS 38.7 N")


ICC, ADOBE = block(0xE2, b"ICC_PROFILE\0\1\1P3"), block(0xEE, b"Adobe\0d\0\0\0\0\1")
PICTURE = block(0xDB, b"table") + block(0xDA, b"scan") + b"\x12\xff\x00\x34\xff\xd0\x56" + block(0xC4, b"more") + block(0xDA, b"scan") + b"\x78\xff\xd9"
ROTATION, PLACE = (0x0112, 3, 1, 6), (0x8825, 4, 1, 0)
TURNED = block(0xE1, b"Exif\0\0MM\0*\0\0\0\x08\0\1\1\x12\0\3\0\0\0\1\0\6\0\0\0\0\0\0")


@pytest.mark.parametrize("before, after", [
    (JFIF + ICC + ADOBE + PICTURE, JFIF + ICC + ADOBE + PICTURE),  # nothing to take out
    (JFIF + exif(PLACE, ROTATION) + ICC + PICTURE, JFIF + TURNED + ICC + PICTURE),
    (exif(ROTATION, PLACE, order="<") + PICTURE, TURNED + PICTURE),
    (exif(PLACE) + PICTURE, PICTURE),
    (block(0xE1, b"http://ns.adobe.com/xap/1.0/\0GPS") + block(0xED, b"Photoshop GPS") + block(0xFE, b"GPS") + PICTURE, PICTURE),
    (block(0xE2, b"MPF\0GPS") + PICTURE + b"\xff\xd8" + exif(PLACE) + PICTURE, PICTURE),  # the second picture of a phone
    *((block(0xE1, b"Exif\0\0" + broken) + PICTURE, PICTURE) for broken in (b"", b"GPS 38.7 N", b"MM\0*\xff\xff\xff\xffGPS", b"MM\0*\0\0\0\x08\0\x09GPS")),
    *((block(marker, name + b" GPS 38.7 N") + PICTURE, PICTURE) for marker in (0xFE, 0xE5, 0xF3) for name in (b"Adobe", b"JFIF\0", b"ICC_PROFILE\0")),
    (block(0xE0, JFIF[4:-2] + b"\3\1GPS 38.7 N") + block(0xEE, ADOBE[4:] + b"GPS") + PICTURE, JFIF + ADOBE + PICTURE),
    (exif(PLACE, ROTATION)[:-6] + b"8.7 N " + b"GPS 38.7 N" + PICTURE, TURNED + PICTURE),  # its length is too short
])
async def test_claude_gets_the_photo_without_metadata(scale, before, after):
    before, after = b"\xff\xd8" + before, b"\xff\xd8" + after
    scale.plan(named("Banana"))
    assert (await scale.post("/name", photo=before))[1]["state"] == "ok"
    assert scale.calls()[-1]["photos"] == [after.hex()]
    assert without_metadata(after) == after


@pytest.mark.parametrize("inside", [
    b"", b"GPS 38.7 N", exif(PLACE), exif(PLACE) + b"\xff\xe1\xff\xffExif", exif(PLACE) + b"\xff\xe1\0\1" + PICTURE,
    b"\xff\xe1\0\x08Exif\0\0GPS" + b"\xff\xd8" + PICTURE,  # a block that ends too early, with a preview picture in it
])
async def test_a_file_without_a_clear_picture_never_reaches_claude(scale, inside):
    scale.plan(named("Banana"))
    photo = b"\xff\xd8" + inside + b"\xff\xd9"
    assert await scale.ask(photo=photo) == (415, {**ECHO, "error": "the photo is not a JPEG"})
    for path in ("/label", "/name", "/photo"):
        assert await scale.post(path, photo=photo) == (415, {"error": "the photo is not a JPEG"})
    assert scale.calls() == []


async def test_an_estimate_from_a_name(scale):
    scale.plan(result(json.dumps({**RICE, "saturated_fat": None})))
    _, said = await scale.post("/estimate", NAME_JSON)
    assert said == {"state": "ok", "basis": "100 g", "estimate": True, "confidence": "high", "values": {
        key: {"value": value} for key, value in {
            "energy_kcal": 130, "energy_kj": 543.9, "fat": 0.3, "carbohydrates": 28, "sugars": 0.1, "fiber": 0.4,
            "proteins": 2.7, "salt": 0.01, "sodium": 0.004}.items()}}
    call, = scale.calls()
    assert call["photos"] == [] and '\n"Cooked white rice"\n' in call["said"]
    assert "WITHOUT fiber" in call["said"]

    scale.plan(result(json.dumps({**RICE, "sugars": 40})))
    assert (await scale.post("/estimate", NAME_JSON))[1]["confidence"] == "low"
    scale.plan(result(json.dumps({**RICE, "known": False})))
    assert await scale.post("/estimate", NAME_JSON) == (200, {"state": "unknown"})


@pytest.mark.parametrize("path, body, good", READINGS)
async def test_the_other_readings_share_limits_and_reasons(scale, monkeypatch, path, body, good):
    scale.plan(good)
    assert await scale.post(path, body, key="wrong") == (401, {"error": "wrong key"})
    bad = ["", "[]", "{}", *(json.dumps({"name": name}) for name in ("", "  ", "x" * 101, "two\nlines", "\ud800", 5))]
    refused = [await scale.post(path, text) for text in bad] if body else [await scale.post(path, photo=None)]
    assert {status for status, _ in refused} == {400}
    if not body:
        assert await scale.post(path, photo=PHOTO[:-2]) == (415, {"error": "the photo is not a JPEG"})
    assert scale.calls() == [] and scale.calls("allowance") == []

    scale.plan(good, allowance=allowance_answer(0.98))
    assert await scale.post(path, body) == (200, {"state": "failed", "reason": "allowance"})
    monkeypatch.setattr(allowance, "_KEPT", {})
    scale.plan(result("no JSON"), good)
    assert (await scale.post(path, body))[1]["state"] == "ok"
    scale.plan(NOT_SIGNED_IN, exit=1)
    assert await scale.post(path, body) == (200, {"state": "failed", "reason": "signin"})
    monkeypatch.setattr(recognise, "ANSWER_LIMIT_S", 0.5)
    scale.plan(good, sleep=30)
    assert await scale.post(path, body) == (200, {"state": "failed", "reason": "timeout"})


async def test_all_readings_stand_in_one_line(scale):
    scale.plan(named("Banana"), sleep=0.4)  # the wrong shape for most of them; only the order matters here
    await asyncio.gather(scale.ask(), *(scale.post(path, body) for path, body, _ in READINGS))
    calls = scale.calls()
    assert len(calls) >= 4 and all(later["start"] >= earlier["end"] for earlier, later in zip(calls, calls[1:]))


@pytest.mark.parametrize("env", [
    {}, {"KITCHEN_SCALE_KEY": " "}, {"KITCHEN_SCALE_KEY": "x", "KITCHEN_SCALE_ROUTE": "paid"},
    *({"KITCHEN_SCALE_KEY": "x", name: "y"} for name in OTHER_WAYS_TO_PAY["claude-p"]),
    {"KITCHEN_SCALE_KEY": "x", "KITCHEN_SCALE_ROUTE": "codex-exec", "OPENAI_API_KEY": "y"},
])
def test_it_refuses_to_start(env):
    with pytest.raises(SettingsError) as refusal:
        Settings.read(env)
    assert "y;" not in str(refusal.value)


def test_the_settings():
    assert Settings.read({"KITCHEN_SCALE_KEY": "x"}) == Settings("x", "claude-p", "sonnet", "127.0.0.1", 8080)
    codex = Settings.read({"KITCHEN_SCALE_KEY": "x", "KITCHEN_SCALE_ROUTE": "codex-exec"})
    assert codex.model is None
    assert {"--skip-git-repo-check", "--ephemeral"} <= set(recognise.ROUTES["codex-exec"][1])
