"""The kitchen scale service against a stand-in ``claude`` that answers in the real shapes (Claude Code 2.1.358, 25 Dec 2026)."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import pytest

from ai_workflow_tools.cli_agents import allowance
from apps.kitchen_scale_recognition import recognise
from apps.kitchen_scale_recognition.app import OTHER_WAYS_TO_PAY, Settings, SettingsError, create_app

pytestmark = pytest.mark.unit

PHOTO = b"\xff\xd8\xff\xe0" + b"not a real picture" * 100 + b"\xff\xd9"
META = {"row": "1798473980_35.0g", "photo": "scale 1.jpg", "grams": 35.0,
        "earlier": [{"grams": 120.0, "parts": [["Tomatoes", 100]]}, {"grams": 5.0, "parts": []},
                    {"grams": 40.0, "parts": [["Rice", 80], ["", 20]]}]}

CLAUDE = """#!%s
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
kind = "allowance" if "stream-json" in sys.argv else "run"
call = {"kind": kind, "argv": sys.argv[1:], "start": time.time(), "said": sys.stdin.read(),
        "photos": [p.read_bytes().hex() for p in sorted(Path("inputs").glob("*"))]}
number = sum(json.loads(line)["kind"] == kind for line in open(here / "calls.jsonl"))
if kind == "run":
    time.sleep(plan["sleep"])
call["end"] = time.time()
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(call) + "\\n")
answers = plan[kind]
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


REFUSED = result("Failed to authenticate. API Error: 401 OAuth access token is invalid.", is_error=True,
                 api_error_status=401, api_error_type="authentication_error")
NOT_SIGNED_IN = result("Not logged in \u00b7 Please run /login", is_error=True)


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

        def plan(self, *run, allowance=None, sleep=0, exit=0):
            (folder / "plan.json").write_text(json.dumps(
                {"run": run, "allowance": [allowance or allowance_answer(0.5)], "sleep": sleep, "exit": exit}))

        def calls(self, kind="run"):
            calls = [json.loads(line) for line in (folder / "calls.jsonl").read_text().splitlines()]
            return [call for call in calls if call["kind"] == kind]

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
    assert "--tools Read --allowedTools Read(./inputs/**)" in argv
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
    assert (await scale.ask(photo=PHOTO[:-2] + bytes(5_000_000) + PHOTO[-2:]))[0] == 200
    assert list(scale.left.iterdir()) == []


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
