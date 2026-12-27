#!/bin/bash

# TGHandyUtils Test Suite
# Unified test runner with support for unit/integration tests and batching

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Default values
TEST_TYPE=""
BATCH_SIZE=""
START_INDEX=0
SHOW_HELP=false
PYTEST_ARGS=""
PYTEST_EXTRA_ARGS=()
SERIAL=false

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        unit|packages|integration|all)
            TEST_TYPE="$1"
            shift
            ;;
        --batch)
            BATCH_SIZE="$2"
            shift 2
            ;;
        --start)
            START_INDEX="$2"
            shift 2
            ;;
        --serial)
            SERIAL=true
            shift
            ;;
        --help|-h)
            SHOW_HELP=true
            shift
            ;;
        --)
            # Everything after -- is passed to pytest
            shift
            PYTEST_ARGS="$@"
            PYTEST_EXTRA_ARGS=("$@")
            break
            ;;
        *)
            echo -e "${RED}Error: Unknown option $1${NC}" >&2
            echo "No tests were run. Test paths and pytest options go after --, for example:" >&2
            echo "   ./test.sh ${TEST_TYPE:-unit} -- $1" >&2
            exit 1
            ;;
    esac
done

# Function to show usage
show_usage() {
    cat << EOF
🧪 TGHandyUtils Test Suite
==========================

Usage: ./test.sh <type> [options] [-- pytest args]

Test Types:
  unit          Run unit tests only (mocked, no API calls)
  packages      Run the three packages' own unit tests on Python 3.11, the lowest version they promise
  integration   Run integration tests (blocked unless ALLOW_PAID_TESTS=1)
  all           Run all tests (blocked unless ALLOW_PAID_TESTS=1)

Options:
  --batch SIZE       Run test files in batches of SIZE (default: all at once)
  --start INDEX      Start from test file INDEX (default: 0, use with --batch)
  --serial           Run a whole unit run in one process (default: one worker per core)
  --help, -h         Show this help message
  --                 Everything after -- is passed to pytest

Basic Examples:
  ./test.sh unit                     # Run all unit tests
  ALLOW_PAID_TESTS=1 ./test.sh integration  # Run paid integration tests intentionally
  ./test.sh unit --batch 50          # Run unit tests in batches of 50
  ./test.sh unit --batch 50 --start 100  # Continue from test 100

Advanced Examples (with pytest args):
  # Run specific test file
  ./test.sh unit -- tests/unit/test_core.py
  
  # Run specific test class
  ./test.sh unit -- tests/unit/test_core.py::TestClassName
  
  # Run specific test method
  ./test.sh unit -- tests/unit/test_core.py::TestClassName::test_method_name
  
  # Run tests with verbose output and stop on first failure
  ./test.sh unit -- -xvs
  
  # Run tests matching a pattern
  ./test.sh unit -- -k "test_parsing"
  
  # Debug a specific integration test
  ALLOW_PAID_TESTS=1 ./test.sh integration -- tests/integration/test_time_parsing.py::TestClass::test_method -xvs
  
  # Show only failed tests from last run
  ./test.sh unit -- --lf
  
  # Whole unit runs use one worker per core; choose another number of workers
  ./test.sh unit -- -n 4

  # Named files run in one process; run them in parallel
  ./test.sh unit -- -n auto packages/ai_workflow_engine/tests/

Common pytest flags:
  -x              Stop on first failure
  -v              Verbose output
  -s              Show print statements
  -k PATTERN      Run tests matching pattern
  --lf            Run last failed tests
  --ff            Run failed tests first
  --tb=short      Shorter traceback format
  --pdb           Drop into debugger on failure

Note: Integration tests use real API keys and may incur costs.
Always run from project root. Direct pytest usage is not supported.
EOF
}

# Show help if requested or if no test type provided
if [ "$SHOW_HELP" = true ] || [ -z "$TEST_TYPE" ]; then
    show_usage
    exit $([ "$SHOW_HELP" = true ] && echo 0 || echo 1)
fi

# Validate test type
if [[ ! "$TEST_TYPE" =~ ^(unit|packages|integration|all)$ ]]; then
    echo -e "${RED}Error: Invalid test type '$TEST_TYPE'${NC}"
    echo ""
    show_usage
    exit 1
fi

# The packages promise an older Python than the bot runs on, so they have their own test image.
TEST_SERVICE=bot-test
MARKER="$TEST_TYPE"
RESULT_SUFFIX=""
if [ "$TEST_TYPE" = "packages" ]; then
    if [ -n "$BATCH_SIZE" ]; then
        echo -e "${RED}Error: --batch does not work with packages; nothing was run.${NC}" >&2
        exit 1
    fi
    TEST_SERVICE=package-test
    MARKER=unit
    RESULT_SUFFIX="packages"
fi

# Warning and hard opt-in for paid integration tests
if [ "$TEST_TYPE" = "integration" ] || [ "$TEST_TYPE" = "all" ]; then
    if [ "${ALLOW_PAID_TESTS:-0}" != "1" ]; then
        echo -e "${RED}❌ Paid integration tests are blocked by default.${NC}"
        echo -e "${YELLOW}   Set ALLOW_PAID_TESTS=1 when you explicitly want real provider/API spend.${NC}"
        echo -e "${YELLOW}   Use ./test.sh unit for mocked no-spend validation.${NC}"
        exit 2
    fi
    echo -e "${YELLOW}⚠️  Paid integration tests enabled by ALLOW_PAID_TESTS=1 and may incur costs.${NC}"
fi

echo "🧪 TGHandyUtils Test Suite"
echo "=========================="
echo "Test type: $TEST_TYPE"
if [ -n "$BATCH_SIZE" ]; then
    echo "Batch size: $BATCH_SIZE tests"
    echo "Starting from index: $START_INDEX"
fi
if [ -n "$PYTEST_ARGS" ]; then
    echo "Pytest args: $PYTEST_ARGS"
fi
echo ""

# Resolve the test environment file before entering infra. Compose v2.20 treats env_file as
# required, while clean tagged checkouts intentionally have no gitignored .env. Keep the checkout
# clean: use the real file when present, otherwise pass a temporary empty file and remove it on exit.
REPO_ROOT="$(cd "$(dirname "$0")" && pwd -P)"
TEMP_TEST_ENV_FILE=""

# Compose otherwise derives the project name from the shared `infra` basename, so test runs from
# independent release checkouts can tear down each other's containers. Keep cleanup stable within
# one checkout while isolating every distinct canonical root.
CHECKOUT_BASENAME="$(printf '%s' "${REPO_ROOT##*/}" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9_-' '-' | cut -c1-24)"
CHECKOUT_FINGERPRINT="$(printf '%s' "$REPO_ROOT" | cksum | awk '{print $1}')"
COMPOSE_PROJECT_NAME="tghandy-test-${CHECKOUT_BASENAME:-repo}-${CHECKOUT_FINGERPRINT}"
export COMPOSE_PROJECT_NAME

cleanup_test_env_file() {
    if [ -n "$TEMP_TEST_ENV_FILE" ]; then
        rm -f "$TEMP_TEST_ENV_FILE"
    fi
}

trap cleanup_test_env_file EXIT

if [ -f "$REPO_ROOT/.env" ]; then
    TG_TEST_ENV_FILE="$REPO_ROOT/.env"
else
    TEMP_TEST_ENV_FILE="$(mktemp "${TMPDIR:-/tmp}/tghandy-test-env.XXXXXX")"
    TG_TEST_ENV_FILE="$TEMP_TEST_ENV_FILE"
    echo -e "${YELLOW}⚠️  No .env found; using a temporary empty test environment.${NC}"
    echo "   Hermetic tiers need no secrets; credentialed suites skip or fail by their own gate."
fi
export TG_TEST_ENV_FILE

# Change to infra directory
cd "$REPO_ROOT/infra"

# Clean up any existing test containers
echo "🧹 Cleaning up previous test runs..."
docker-compose -f docker-compose.test.yml down --remove-orphans --volumes 2>/dev/null || true

# Create test results directory
mkdir -p test-results

# The checkout is mounted into the container, so only the image can hold stale libraries. Compose
# builds a missing image but never replaces an old one, so build again when an input changed.
IMAGE_INPUTS="$(cd "$REPO_ROOT" && cat pyproject.toml uv.lock infra/Dockerfile infra/docker-compose.test.yml packages/*/pyproject.toml 2>/dev/null | cksum | awk '{print $1}')" || true
export TG_TEST_IMAGE_INPUTS="$IMAGE_INPUTS"
echo "Test image inputs: $IMAGE_INPUTS"
TEST_IMAGE="${COMPOSE_PROJECT_NAME}-${TEST_SERVICE}"
BUILT_INPUTS="$(docker image inspect --format '{{index .Config.Labels "tghandyutils.test-image-inputs"}}' "$TEST_IMAGE" 2>/dev/null || true)"
if [ "$BUILT_INPUTS" != "$IMAGE_INPUTS" ]; then
    echo "📦 Building the test image (missing, or its dependencies changed)..."
    OLD_IMAGE="$(docker image inspect --format '{{.Id}}' "$TEST_IMAGE" 2>/dev/null || true)"
    docker-compose -f docker-compose.test.yml build "$TEST_SERVICE"
    # The new image takes over the name and Docker keeps the old one without a name: remove it, or
    # every change of a dependency leaves gigabytes behind. One with another name, or in use, stays.
    if [ -n "$OLD_IMAGE" ] && [ "$(docker image inspect --format '{{len .RepoTags}}' "$OLD_IMAGE" 2>/dev/null)" = "0" ]; then
        docker rmi "$OLD_IMAGE" >/dev/null 2>&1 && echo "🧹 Removed the replaced test image." || true
    fi
fi

# Function to run tests (with or without batching)
run_tests() {
    local test_files="$1"
    local batch_label="$2"
    
    local extra_args=("${PYTEST_EXTRA_ARGS[@]}")
    # The paid tiers stay in one process: they share accounts and rate limits.
    if [ "$MARKER" = "unit" ] && [ "$SERIAL" = false ] && [ -n "$test_files" ]; then
        extra_args=(-n auto --dist worksteal "${extra_args[@]}")
    fi
    local coverage_suffix=""
    local coverage_html_dir="htmlcov"
    if [ -n "$batch_label" ]; then
        coverage_suffix="-$batch_label"
        coverage_html_dir="htmlcov-$batch_label"
        # The coverage floor is for the whole suite; a part of it cannot reach it.
        extra_args=(--cov-fail-under=0 "${extra_args[@]}")
    fi
    
    # Parallel workers share the mounted checkout: one could read a .pyc that another is writing.
    TEST_TARGETS="$test_files" docker-compose -f docker-compose.test.yml run --rm \
        -e RUNNING_IN_DOCKER=1 \
        -e PYTHONDONTWRITEBYTECODE=1 \
        -e TEST_TARGETS \
        "$TEST_SERVICE" bash -c '
            echo "Running tests..."
            args=(python -m pytest)
            if [ -n "$TEST_TARGETS" ]; then
                read -r -a targets <<< "$TEST_TARGETS"
                args+=("${targets[@]}")
            fi
            args+=(-v)
            if [ "$1" != "all" ]; then
                args+=(-m "$1")
            fi
            args+=(
                --log-cli-level=DEBUG
                --log-cli-format="%(asctime)s [%(levelname)s] %(name)s - %(message)s"
                --cov=services
                --cov=ai_workflow_engine
                --cov=ai_workflow_tools
                --cov=ai_workflow_viewer
                --cov=platforms
                --cov=database
                --cov=models
                --cov=core
                --cov-report=term-missing
                --cov-report=html:/app/test-results/"$2"
                --cov-report=xml:/app/test-results/coverage"$3".xml
                --junit-xml=/app/test-results/junit"$3".xml
            )
            shift 3
            args+=("$@")
            "${args[@]}"
        ' bash "$MARKER" "$coverage_html_dir" "$coverage_suffix" "${extra_args[@]}"
}

# Run tests with or without batching
if [ -n "$BATCH_SIZE" ]; then
    echo "📋 Collecting test files..."
    
    # Collect test files based on marker
    MARKER_FILTER=""
    if [ "$TEST_TYPE" != "all" ]; then
        MARKER_FILTER="-m $TEST_TYPE"
    fi
    
    # addopts is cleared because its own -q, on top of this one, replaces test ids with counts.
    if ! COLLECTED=$(docker-compose -f docker-compose.test.yml run --rm -T -e RUNNING_IN_DOCKER=1 bot-test bash -c "python -m pytest -o addopts= --collect-only -q $MARKER_FILTER tests packages/ai_workflow_engine/tests packages/ai_workflow_tools/tests packages/ai_workflow_viewer/tests"); then
        printf '%s\n' "$COLLECTED" | grep -v '::' | tail -40 >&2 || true
        echo -e "${RED}❌ Could not collect the tests; nothing was run.${NC}" >&2
        exit 1
    fi
    TEST_FILES=$(printf '%s\n' "$COLLECTED" | tr -d '\r' | sed -n 's/^\([^ :]*\.py\)::.*/\1/p' | sort -u)
    
    # Convert to array
    IFS=$'\n' read -rd '' -a TEST_ARRAY <<<"$TEST_FILES" || true
    TOTAL_FILES=${#TEST_ARRAY[@]}
    
    echo "Found $TOTAL_FILES test files"
    echo ""
    
    # Calculate batch
    END_INDEX=$((START_INDEX + BATCH_SIZE))
    if [ $END_INDEX -gt $TOTAL_FILES ]; then
        END_INDEX=$TOTAL_FILES
    fi
    
    # Extract batch
    BATCH_FILES=()
    for ((i=START_INDEX; i<END_INDEX; i++)); do
        if [ $i -lt $TOTAL_FILES ]; then
            BATCH_FILES+=("${TEST_ARRAY[$i]}")
        fi
    done
    
    if [ ${#BATCH_FILES[@]} -eq 0 ]; then
        echo -e "${RED}❌ No tests in this batch range${NC}"
        exit 1
    fi
    
    echo "🚀 Running batch: tests $START_INDEX-$((END_INDEX-1)) of $TOTAL_FILES"
    echo "Test files in this batch:"
    printf '%s\n' "${BATCH_FILES[@]}" | sed 's/^/  - /'
    echo ""
    
    # Join test files with space
    TEST_FILES_STR="${BATCH_FILES[*]}"
    
    # Run the batch
    if run_tests "$TEST_FILES_STR" "batch-${START_INDEX}"; then
        echo ""
        echo -e "${GREEN}✅ Batch completed successfully!${NC}"
        echo ""
        echo "📊 Batch Results:"
        echo "- HTML Coverage: infra/test-results/htmlcov-batch-${START_INDEX}/index.html"
        echo "- XML Coverage: infra/test-results/coverage-batch-${START_INDEX}.xml"
        echo "- JUnit XML: infra/test-results/junit-batch-${START_INDEX}.xml"
        
        # Show next batch command if needed
        if [ $END_INDEX -lt $TOTAL_FILES ]; then
            echo ""
            echo "🔄 To run next batch:"
            echo "   ./test.sh $TEST_TYPE --batch $BATCH_SIZE --start $END_INDEX"
        else
            echo ""
            echo "🎉 All batches complete!"
        fi
        
        exit_code=0
    else
        echo ""
        echo -e "${RED}❌ Batch failed!${NC}"
        echo ""
        echo "🔄 To retry this batch:"
        echo "   ./test.sh $TEST_TYPE --batch $BATCH_SIZE --start $START_INDEX"
        exit_code=1
    fi
else
    # Run all tests at once
    echo "🚀 Starting test container..."
    echo ""
    
    # If PYTEST_ARGS contains test files/patterns, use those instead of "tests/"
    if [[ "$PYTEST_ARGS" == *"tests/"* ]] || [[ "$PYTEST_ARGS" == *"::"* ]]; then
        # User specified test files, don't add "tests/"
        TEST_TARGET=""
    else
        # No specific files: run the product suite plus package-local suites
        TEST_TARGET="packages/ai_workflow_engine/tests/ packages/ai_workflow_tools/tests/ packages/ai_workflow_viewer/tests/"
        [ "$TEST_TYPE" = "packages" ] || TEST_TARGET="tests/ $TEST_TARGET"
    fi
    
    if run_tests "$TEST_TARGET" "$RESULT_SUFFIX"; then
        echo ""
        echo -e "${GREEN}✅ Tests completed successfully!${NC}"
        echo ""
        echo "📊 Test Results:"
        echo "- HTML Coverage Report: infra/test-results/htmlcov${RESULT_SUFFIX:+-$RESULT_SUFFIX}/index.html"
        echo "- XML Coverage Report: infra/test-results/coverage${RESULT_SUFFIX:+-$RESULT_SUFFIX}.xml"
        echo "- JUnit XML: infra/test-results/junit${RESULT_SUFFIX:+-$RESULT_SUFFIX}.xml"
        
        # Show brief coverage summary if available
        if [ -z "$RESULT_SUFFIX" ] && [ -f "test-results/coverage.xml" ]; then
            echo ""
            echo "📈 Coverage Summary:"
            grep -o 'line-rate="[^"]*"' test-results/coverage.xml | head -1 | sed 's/line-rate="//g' | sed 's/"//g' | awk '{printf "Line Coverage: %.1f%%\n", $1*100}'
        fi
        
        exit_code=0
    else
        echo ""
        echo -e "${RED}❌ Tests failed!${NC}"
        echo ""
        echo "💡 Tip: If tests are timing out, try running in batches:"
        echo "   ./test.sh $TEST_TYPE --batch 50"
        exit_code=1
    fi
fi

# Cleanup
echo ""
echo "🧹 Cleaning up test containers..."
docker-compose -f docker-compose.test.yml down --remove-orphans --volumes 2>/dev/null || true

exit $exit_code
