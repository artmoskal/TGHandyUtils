"""Unit tests for application config backed by workflow profiles."""

import json
import os
import re
import subprocess
import sys
import ast
from pathlib import Path

import pytest
import yaml

from ai_workflow_engine.config_loader import assert_no_config_secrets

pytestmark = pytest.mark.unit


def _run_config_probe(extra_env=None):
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("ANKI_", "WORKFLOW_")):
            env.pop(key)
    env.pop("OPENAI_PROMPT_CACHE_KEY_PREFIX", None)
    env.pop("OPENAI_PROMPT_CACHE_RETENTION", None)
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env.update(extra_env or {})
    env["PYTHONPATH"] = os.pathsep.join([str(repo_root), env.get("PYTHONPATH", "")])

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; "
                "from config import Config; "
                "print(json.dumps({"
                "'card_model': Config.ANKI_CARD_MODEL, "
                "'image_provider': Config.ANKI_IMAGE_PROVIDER, "
                "'image_model': Config.ANKI_IMAGE_MODEL, "
                "'style_ref': Config.ANKI_STYLE_DESIGN_REFERENCE_IMAGE, "
                "'voice_id': Config.ANKI_ELEVENLABS_VOICE_ID, "
                "'max_text_calls': Config.WORKFLOW_MAX_TEXT_CALLS_PER_RUN"
                "}))"
            ),
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_application_config_reads_non_secret_defaults_from_yaml():
    data = _run_config_probe()

    assert data["card_model"] == "gpt-6-luna"
    # ChatGPT-browser subscription is the profile default since FR-1 (reference images)
    # shipped; the browser service exposes no model choice — 'chatgpt-web' is the label.
    assert data["image_provider"] == "chatgpt"
    assert data["image_model"] == "chatgpt-web"
    assert data["style_ref"] == "assets/anki/ppla-design-reference-v2.png"
    assert data["voice_id"] == "bBNhdwrIjl4fcVYiRbT2"
    assert data["max_text_calls"] == 16


def test_every_metered_default_model_has_a_price():
    """A model that the price table does not know would show no cost at all."""
    from ai_workflow_engine.pricing import estimate_cost_usd

    root = Path(__file__).resolve().parents[2]
    metered = {(entry["provider"], entry["model"])
               for name in ("workflow.yaml", "anki.profile.yaml")
               for entry in yaml.safe_load((root / "config" / name).read_text())["models"].values()
               if entry["provider"] in ("openai", "gemini")}
    assert len(metered) >= 5
    for _, model in metered:
        operation = "image" if "image" in model or "banana" in model else "chat"
        assert estimate_cost_usd(model, operation, 1000, 1000), model


def test_documented_switches_work_and_ignored_names_are_reported():
    names = ("CLAUDE_P", "CODEX", "CHATGPT_BROWSER")
    script = (
        "import json; from config import Config, config_warnings; "
        "print(json.dumps([Config.WORKFLOW_DEBUG_TRACE_ENABLED, Config.ANKI_CLAUDE_P_TIMEOUT_SECONDS, "
        "Config.ANKI_CODEX_TIMEOUT_SECONDS, Config.ANKI_CHATGPT_BROWSER_TIMEOUT_SECONDS, "
        "Config.ANKI_CHATGPT_BROWSER_RATE_WAIT_MAX_SECONDS, config_warnings()]))"
    )

    def probe(**extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANKI_", "WORKFLOW_"))}
        root = str(Path(__file__).resolve().parents[2])
        env.update(PYTHON_DOTENV_DISABLED="1", PYTHONPATH=os.pathsep.join([root, env.get("PYTHONPATH", "")]), **extra)
        result = subprocess.run([sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert probe() == [False, 240, 240, 340, 1200, []]
    assert probe(
        WORKFLOW_DEBUG_TRACE_ENABLED="true",
        ANKI_CHATGPT_BROWSER_RATE_WAIT_MAX_SECONDS="9",
        ANKI_OBSERVATION_DIR="elsewhere",
        ANKI_NO_SUCH_SETTING="1",
        **{f"ANKI_{name}_TIMEOUT_SECONDS": "7" for name in names},
    ) == [True, 7, 7, 7, 9, ["Unsupported env override ignored: ANKI_NO_SUCH_SETTING"]]


def test_application_config_accepts_product_transition_and_generic_overrides():
    data = _run_config_probe(
        {
            "ANKI_CARD_MODEL": "gpt-5.4",
            "ANKI_IMAGE_PROVIDER": "gemini",
            "WORKFLOW_MAX_TEXT_CALLS_PER_RUN": "3",
        }
    )

    assert data["card_model"] == "gpt-5.4"
    assert data["image_provider"] == "gemini"
    assert data["image_model"] == "gemini-nano-banana-3"
    assert data["max_text_calls"] == 3


def test_committed_workflow_config_files_contain_no_secrets():
    repo_root = Path(__file__).resolve().parents[2]

    for path in sorted((repo_root / "config").glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        assert_no_config_secrets(data, source=str(path))


def test_application_config_direct_env_reads_are_secrets_or_deployment_knobs():
    repo_root = Path(__file__).resolve().parents[2]
    text = (repo_root / "config.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    direct_env_keys = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "getenv"
            and isinstance(func.value, ast.Name)
            and func.value.id == "os"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            direct_env_keys.add(node.args[0].value)
    allowed = {
        "TELEGRAM_BOT_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_PROMPT_CACHE_KEY_PREFIX",
        "OPENAI_PROMPT_CACHE_RETENTION",
        "ELEVENLABS_API_KEY",
        "DATABASE_PATH",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "LOG_LEVEL",
        "LOG_FORMAT",
        "LOG_FILE",
        "ANKI_OBSERVATION_DIR",
        "OBSERVATION_DIR",
        "LLM_BASE_URL",
        "LLM_API_KEY",
        # Deployment knob: per-deployment endpoint of the ChatGPT-browser service on the
        # always-on box (Tailscale address). No default — selecting the provider without
        # it fails loudly.
        "CHATGPT_BROWSER_API_URL",
        # Secret consumed by the secured browser transport. The application config owns
        # environment sourcing; downstream factories receive only the resolved value.
        "CHATGPT_BROWSER_API_TOKEN",
    }

    assert direct_env_keys == allowed


def test_gemini_key_is_used_without_stray_spaces():
    root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
    env.update({"GEMINI_API_KEY": " key\n"})
    script = (
        "from config import Config; print(repr(Config.GEMINI_API_KEY))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "'key'"


def _pytest_mark_names(node):
    if isinstance(node, ast.Attribute):
        value = node.value
        if (
            isinstance(value, ast.Attribute)
            and value.attr == "mark"
            and isinstance(value.value, ast.Name)
            and value.value.id == "pytest"
        ):
            return {node.attr}
    if isinstance(node, ast.Call):
        return _pytest_mark_names(node.func)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        names = set()
        for item in node.elts:
            names.update(_pytest_mark_names(item))
        return names
    return set()


def _tests_with_marks(source: str) -> list[tuple[str, set[str]]]:
    """Every test in a module, inside classes too, with all the marks that apply to it."""

    found: list[tuple[str, set[str]]] = []

    def visit(body, inherited: set[str], prefix: str) -> None:
        marks = set(inherited)
        for node in body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets
            ):
                marks.update(_pytest_mark_names(node.value))
        for node in body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            own = set(marks)
            for decorator in node.decorator_list:
                own.update(_pytest_mark_names(decorator))
            if isinstance(node, ast.ClassDef):
                if node.name.startswith("Test"):
                    visit(node.body, own, f"{prefix}{node.name}::")
            elif node.name.startswith("test_"):
                found.append((f"{prefix}{node.name}", own))

    visit(ast.parse(source).body, set(), "")
    return found


def _all_tests_with_marks() -> list[tuple[str, set[str]]]:
    repo_root = Path(__file__).resolve().parents[2]
    roots = [
        repo_root / "tests",
        repo_root / "packages" / "ai_workflow_engine" / "tests",
        repo_root / "packages" / "ai_workflow_tools" / "tests",
        repo_root / "packages" / "ai_workflow_viewer" / "tests",
    ]
    return [
        (f"{path.relative_to(repo_root)}::{name}", marks)
        for root in roots
        for path in sorted(root.rglob("test_*.py"))
        for name, marks in _tests_with_marks(path.read_text(encoding="utf-8"))
    ]


def test_tier_guards_see_tests_inside_classes():
    source = """
import pytest

class TestPlain:
    def test_unmarked(self): ...

    @pytest.mark.unit
    def test_marked(self): ...

@pytest.mark.integration
class TestDecorated:
    def test_inherits(self): ...

class TestAssigned:
    pytestmark = pytest.mark.unit

    @pytest.mark.integration
    def test_both(self): ...
"""
    assert _tests_with_marks(source) == [
        ("TestPlain::test_unmarked", set()),
        ("TestPlain::test_marked", {"unit"}),
        ("TestDecorated::test_inherits", {"integration"}),
        ("TestAssigned::test_both", {"unit", "integration"}),
    ]


def test_test_files_do_not_mix_unit_and_integration_markers():
    """A test item selected by both tiers makes wrapper results untrustworthy."""

    offenders = [name for name, marks in _all_tests_with_marks() if {"unit", "integration"} <= marks]

    assert not offenders, "tests marked as both unit and integration:\n" + "\n".join(offenders)


def test_every_test_carries_a_tier_marker():
    """The OTHER half of the marker hazard (bit us 2026-07-03): a test with NO tier
    marker is silently deselected from BOTH tiers and never runs anywhere."""

    tier_marks = {"unit", "integration", "api"}
    offenders = [name for name, marks in _all_tests_with_marks() if not (tier_marks & marks)]

    assert not offenders, (
        "tests with NO tier marker (never selected by any tier):\n" + "\n".join(offenders)
    )


def test_test_wrapper_preserves_pytest_args_as_array():
    """The wrapper must pass pytest args like ``-k 'a or b'`` without word-splitting."""

    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "test.sh"
    text = script.read_text(encoding="utf-8")

    assert 'PYTEST_EXTRA_ARGS=("$@")' in text
    assert 'args+=("$@")' in text
    assert "python -m pytest $test_files" not in text
    subprocess.run(["bash", "-n", str(script)], check=True)


def _invoke_copied_test_wrapper(
    tmp_path: Path, *wrapper_args: str, dotenv: str | None = None
) -> tuple[subprocess.CompletedProcess, Path]:
    """Run a copy of test.sh against a fake docker-compose that records what it was asked.

    A collection request runs for real, inside the copied checkout; everything else is only
    recorded, so no nested container or nested suite ever starts."""
    repo_root = tmp_path / "repo"
    infra = repo_root / "infra"
    bin_dir = tmp_path / "bin"
    trace = tmp_path / "compose-env-paths.txt"
    # Idempotent so one checkout can be exercised more than once: project-name STABILITY across
    # repeated runs is what keeps a run's startup cleanup addressing its own containers.
    infra.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(exist_ok=True)
    source_root = Path(__file__).resolve().parents[2]
    (repo_root / "test.sh").write_bytes((source_root / "test.sh").read_bytes())
    (infra / "docker-compose.test.yml").write_bytes(
        (source_root / "infra" / "docker-compose.test.yml").read_bytes()
    )
    if dotenv is not None:
        (repo_root / ".env").write_text(dotenv, encoding="utf-8")

    fake_compose = bin_dir / "docker-compose"
    fake_compose.write_text(
        "\n".join(
            [
                "#!/bin/bash",
                'test -f "$TG_TEST_ENV_FILE"',
                'test -n "$COMPOSE_PROJECT_NAME"',
                'printf "%s\\t%s\\n" "$TG_TEST_ENV_FILE" "$COMPOSE_PROJECT_NAME" >> "$TEST_ENV_TRACE"',
                'printf "%s | targets=%s\\n" "${*//$\'\\n\'/ }" "$TEST_TARGETS" >> "$TEST_ENV_TRACE.calls"',
                'if [[ "${*: -1}" == *--collect-only* ]]; then cd .. && exec bash -c "${*: -1}"; fi',
                "exit 0",
                "",
            ]
        ),
        encoding="utf-8",
    )
    fake_compose.chmod(0o755)
    trace.write_text("", encoding="utf-8")  # each call observes only its own compose invocations
    trace.with_name(trace.name + ".calls").write_text("", encoding="utf-8")
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TEST_ENV_TRACE": str(trace),
    }
    completed = subprocess.run(
        ["bash", str(repo_root / "test.sh"), *wrapper_args],
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, trace


def _run_copied_test_wrapper(tmp_path: Path, *, dotenv: str | None) -> tuple[Path, str, str]:
    completed, trace = _invoke_copied_test_wrapper(tmp_path, "unit", dotenv=dotenv)
    assert completed.returncode == 0, completed.stderr
    rows = [line.split("\t", 1) for line in trace.read_text(encoding="utf-8").splitlines()]
    paths = {Path(path) for path, _project in rows}
    projects = {project for _path, project in rows}
    assert len(paths) == 1
    assert len(projects) == 1
    return paths.pop(), projects.pop(), completed.stdout


def test_test_wrapper_uses_and_removes_temporary_env_outside_clean_checkout(tmp_path: Path):
    selected, _project, stdout = _run_copied_test_wrapper(tmp_path, dotenv=None)
    copied_repo = tmp_path / "repo"
    repo_root = Path(__file__).resolve().parents[2]
    operations = (
        repo_root / "packages" / "ai_workflow_engine" / "docs" / "operations.md"
    ).read_text(encoding="utf-8")

    assert selected.is_absolute()
    assert copied_repo not in selected.parents
    assert not selected.exists()
    assert not (copied_repo / ".env").exists()
    assert "temporary empty test environment" in stdout
    assert "creates a permission-restricted" in operations
    assert "no operator-created `.env`" in " ".join(operations.split())


def test_test_wrapper_preserves_real_dotenv_without_deleting_it(tmp_path: Path):
    dotenv = "CHATGPT_BROWSER_API_TOKEN=not-a-real-secret\n"
    selected, _project, stdout = _run_copied_test_wrapper(tmp_path, dotenv=dotenv)
    expected = tmp_path / "repo" / ".env"

    assert selected == expected
    assert expected.read_text(encoding="utf-8") == dotenv
    assert "temporary empty test environment" not in stdout


def test_test_wrapper_uses_stable_checkout_unique_compose_projects(tmp_path: Path):
    checkout_a = tmp_path / "checkout-a"
    _env_a1, project_a1, _stdout_a1 = _run_copied_test_wrapper(checkout_a, dotenv=None)
    _env_a2, project_a2, _stdout_a2 = _run_copied_test_wrapper(checkout_a, dotenv=None)
    _env_b, project_b, _stdout_b = _run_copied_test_wrapper(tmp_path / "checkout-b", dotenv=None)

    assert project_a1.startswith("tghandy-test-")
    assert project_b.startswith("tghandy-test-")
    # STABLE within one checkout: the second run's startup teardown must still address the
    # containers the first run left behind, so the name cannot vary per invocation.
    assert project_a1 == project_a2
    # UNIQUE across checkouts: overlapping release-gate runs must not tear each other down.
    assert project_a1 != project_b


def test_test_wrapper_refuses_a_test_path_without_the_separator(tmp_path: Path):
    """A path without ``--`` ran nothing yet exited 0, which reads as a passing run."""

    completed, trace = _invoke_copied_test_wrapper(tmp_path, "unit", "tests/unit/test_core.py")

    assert completed.returncode != 0
    assert "./test.sh unit -- tests/unit/test_core.py" in completed.stderr
    assert trace.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(
    ("wrapper_args", "parallel"),
    [
        (("unit",), True),
        (("unit", "--serial"), False),
        (("unit", "--", "tests/unit/test_core.py"), False),
        (("integration",), False),
    ],
)
def test_test_wrapper_runs_only_whole_unit_runs_in_parallel(tmp_path: Path, monkeypatch, wrapper_args, parallel):
    monkeypatch.setenv("ALLOW_PAID_TESTS", "1")  # docker-compose is a fake here; nothing runs
    completed, trace = _invoke_copied_test_wrapper(tmp_path, *wrapper_args)

    assert completed.returncode == 0, completed.stderr
    calls = trace.with_name(trace.name + ".calls").read_text(encoding="utf-8")
    assert "targets=" in calls
    assert ("-n auto --dist worksteal" in calls) is parallel


def test_test_wrapper_runs_the_packages_alone_on_their_lowest_python(tmp_path: Path):
    completed, trace = _invoke_copied_test_wrapper(tmp_path, "packages")

    assert completed.returncode == 0, completed.stderr
    calls = trace.with_name(trace.name + ".calls").read_text(encoding="utf-8").splitlines()
    run = next(call for call in calls if " run --rm" in call)
    assert " package-test bash" in run and "targets=packages/ai_workflow_engine/tests/" in run
    assert "targets=tests/" not in run and "junit" in run and " unit htmlcov-packages -packages " in run
    compose = (tmp_path / "repo" / "infra" / "docker-compose.test.yml").read_text(encoding="utf-8")
    assert re.search(r"PYTHON_IMAGE: python:3\.11-", compose)  # the packages say requires-python >=3.11

    refused, trace = _invoke_copied_test_wrapper(tmp_path, "packages", "--batch", "5")
    assert refused.returncode == 1 and trace.read_text(encoding="utf-8") == ""


def test_test_wrapper_help_still_succeeds(tmp_path: Path):
    completed, _trace = _invoke_copied_test_wrapper(tmp_path, "--help")

    assert completed.returncode == 0
    assert "Usage: ./test.sh" in completed.stdout


def _write_sandbox_suite(tmp_path: Path, files: dict[str, str]) -> None:
    source_root = Path(__file__).resolve().parents[2]
    sandbox = tmp_path / "repo"
    for directory in (
        "tests",
        "packages/ai_workflow_engine/tests",
        "packages/ai_workflow_tools/tests",
        "packages/ai_workflow_viewer/tests",
    ):
        (sandbox / directory).mkdir(parents=True)
    # The real pytest.ini matters: its own ``-q`` is what hid the collected test ids.
    (sandbox / "pytest.ini").write_bytes((source_root / "pytest.ini").read_bytes())
    for name, body in files.items():
        (sandbox / name).write_text(body, encoding="utf-8")


def test_test_wrapper_batches_the_collected_files_of_one_tier(tmp_path: Path):
    unit = "import pytest\n\n@pytest.mark.unit\ndef test_{0}():\n    pass\n"
    _write_sandbox_suite(
        tmp_path,
        {
            "tests/test_a.py": unit.format("a"),
            "tests/test_b.py": unit.format("b"),
            "tests/test_c.py": unit.format("c"),
            "tests/test_paid.py": unit.format("paid").replace("unit", "integration"),
        },
    )

    completed, trace = _invoke_copied_test_wrapper(tmp_path, "unit", "--batch", "2")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "Found 3 test files" in completed.stdout
    calls = trace.with_name(trace.name + ".calls").read_text(encoding="utf-8")
    assert "targets=tests/test_a.py tests/test_b.py\n" in calls
    assert "test_paid.py" not in calls
    # One batch cannot reach the whole suite's coverage floor, so it must not be held to it.
    assert "--cov-fail-under=0" in calls


def test_test_wrapper_shows_why_batch_collection_failed(tmp_path: Path):
    _write_sandbox_suite(tmp_path, {"tests/test_broken.py": "import no_such_module_here\n"})

    completed, _trace = _invoke_copied_test_wrapper(tmp_path, "unit", "--batch", "2")

    assert completed.returncode != 0
    assert "no_such_module_here" in completed.stdout + completed.stderr


def test_test_wrapper_never_collects_a_batch_by_running_it():
    """``all --batch`` once left out --collect-only and so ran every paid suite silently."""

    text = (Path(__file__).resolve().parents[2] / "test.sh").read_text(encoding="utf-8")

    assert "python -m pytest -o addopts= --collect-only " in text


def test_test_wrapper_builds_the_image_for_the_current_dependencies(tmp_path: Path):
    """The checkout is mounted, but installed libraries come only from the image."""

    (tmp_path / "repo").mkdir()
    lock_file = tmp_path / "repo" / "uv.lock"
    labels = []
    for pinned in ("openai==1", "openai==1", "openai==2"):
        lock_file.write_text(pinned, encoding="utf-8")
        completed, trace = _invoke_copied_test_wrapper(tmp_path, "unit")
        assert completed.returncode == 0, completed.stderr
        calls = trace.with_name(trace.name + ".calls").read_text(encoding="utf-8")
        assert calls.index(" build bot-test") < calls.index(" run --rm")
        labels.append(re.search(r"Test image inputs: (\S+)", completed.stdout).group(1))

    assert labels[0] == labels[1]
    assert labels[1] != labels[2]


@pytest.mark.unit
def test_engine_runtime_limits_is_the_one_app_budget_boundary():
    """R1: the application normalizes its ceilings ONCE into typed RuntimeLimits.
    Real Config defaults must produce the historical ceilings (text=16, image=1, USD
    unlimited via the 0-means-no-cap convention)."""
    from config import Config, engine_runtime_limits

    limits = engine_runtime_limits(Config)

    assert limits.max_text_calls == 16
    assert limits.max_image_calls == 1
    assert limits.max_estimated_usd is None  # config default 0 == "no cap" -> typed None
    # absent app fields stay unbounded rather than inventing ceilings
    assert limits.max_worker_calls is None
    assert limits.max_input_tokens_per_call is None


@pytest.mark.unit
def test_engine_runtime_limits_is_mock_safe_and_never_invents_caps():
    from unittest.mock import Mock

    from config import engine_runtime_limits

    limits = engine_runtime_limits(Mock())

    assert limits.max_text_calls is None
    assert limits.max_estimated_usd is None
    assert engine_runtime_limits(None).max_text_calls is None


def test_dollar_settings_accept_decimal_amounts():
    root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
    env.update({"WORKFLOW_MAX_ESTIMATED_USD_PER_RUN": "0.50", "ANKI_ELEVENLABS_USD_PER_1K_CHARS": "0.20"})
    script = (
        "import json; from config import Config; "
        "print(json.dumps([Config.WORKFLOW_MAX_ESTIMATED_USD_PER_RUN, Config.ANKI_ELEVENLABS_USD_PER_1K_CHARS]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [0.5, 0.2]


@pytest.mark.unit
def test_reminder_profile_restores_run_ceilings_from_the_app_boundary():
    """R1 regression (the review's #1 finding): the reminder graph lost its per-run
    text/image ceilings when the host-config duck-read was deleted. The profile must now
    carry them from the typed app boundary, and its structural limits stay reminder-shaped."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from config import Config
    from services.content.reminder_generation_graph import ReminderGenerationGraph

    graph = ReminderGenerationGraph(
        parsing_service=SimpleNamespace(config=Config), task_service=Mock()
    )
    profile = graph._workflow_profile()

    assert profile.limits.max_text_calls == 16
    assert profile.limits.max_image_calls == 1
    assert profile.limits.max_estimated_usd is None
    assert profile.limits.max_steps == 8
    assert profile.limits.max_retries == 0
    assert profile.limits.max_parallel_children == 1

    # behavior probe: the registered engine profile is what the runner executes under
    engine = graph._engine()
    registered = engine._profiles["reminder_generation"]
    assert registered.limits.max_text_calls == 16

    from ai_workflow_engine.budget import budget_from_limits

    assert budget_from_limits(registered.limits).max_text_calls == 16


def test_every_per_run_limit_can_be_set():
    root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
    env.update({
        "WORKFLOW_MAX_WORKER_CALLS_PER_RUN": "1",
        "WORKFLOW_MAX_INPUT_TOKENS_PER_CALL": "2",
        "WORKFLOW_MAX_OUTPUT_TOKENS_PER_CALL": "3",
        "WORKFLOW_MAX_IMAGES_PER_CALL": "4",
        "WORKFLOW_MAX_ESTIMATED_USD_PER_CALL": "0.5",
    })
    script = (
        "import json; from config import Config, engine_runtime_limits; l = engine_runtime_limits(Config); "
        "print(json.dumps([l.max_worker_calls, l.max_input_tokens_per_call, l.max_output_tokens_per_call, "
        "l.max_images_per_call, l.max_estimated_usd_per_call]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [1, 2, 3, 4, 0.5]


@pytest.mark.unit
def test_engine_runtime_limits_rejects_malformed_budget_settings_loudly():
    """R13 (recheck finding #5): a typo'd ceiling must never silently mean 'no cap'.
    Negative, non-finite, boolean, and unparseable values raise ValueError naming the
    setting; only genuinely-absent shapes (None, empty string, exact 0) mean no cap."""

    from types import SimpleNamespace

    from config import engine_runtime_limits

    def cfg(**overrides):
        return SimpleNamespace(**overrides)

    for bad in (-5, "-5", "abc", "1.5", True, False):
        with pytest.raises(ValueError, match="WORKFLOW_MAX_TEXT_CALLS_PER_RUN"):
            engine_runtime_limits(cfg(WORKFLOW_MAX_TEXT_CALLS_PER_RUN=bad))

    for bad in (-0.5, "nan", "inf", float("nan"), float("inf"), "abc", True):
        with pytest.raises(ValueError, match="WORKFLOW_MAX_ESTIMATED_USD_PER_RUN"):
            engine_runtime_limits(cfg(WORKFLOW_MAX_ESTIMATED_USD_PER_RUN=bad))


@pytest.mark.unit
def test_engine_runtime_limits_keeps_legacy_no_cap_shapes_lenient():
    """R13 pair: the legacy 'not configured' shapes still mean no cap — exact 0 (the app's
    historical convention), None, and empty string; valid positives pass through typed."""

    from types import SimpleNamespace

    from config import engine_runtime_limits

    def cfg(**overrides):
        return SimpleNamespace(**overrides)

    for none_like in (0, "0", None, "", "  "):
        limits = engine_runtime_limits(cfg(WORKFLOW_MAX_TEXT_CALLS_PER_RUN=none_like))
        assert limits.max_text_calls is None, f"{none_like!r} must mean 'no cap'"

    assert (
        engine_runtime_limits(cfg(WORKFLOW_MAX_TEXT_CALLS_PER_RUN="12")).max_text_calls == 12
    )
    assert (
        engine_runtime_limits(
            cfg(WORKFLOW_MAX_ESTIMATED_USD_PER_RUN="0.25")
        ).max_estimated_usd
        == 0.25
    )
