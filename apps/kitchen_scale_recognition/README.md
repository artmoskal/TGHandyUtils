# Kitchen scale recognition

One small HTTP service. It takes a photo of what is on a kitchen scale, usually food but any object is named, and names what the newest addition brought in, with rough shares.
It asks Claude Code under a subscription, through this repository's engine. It never uses a paid API key.

## Request and answer

`POST /recognise`, multipart form, header `Authorization: Bearer <key>`:

- `photo`: a complete JPEG (its start and end markers are checked), at most 16 MiB for the whole request.
- `meta`: `{"row": "...", "photo": "<file name>", "grams": 35.0, "earlier": [{"grams": 120.0, "parts": [["Tomatoes", 100]]}]}`

| Case | HTTP | Body, always with the same `row` and `photo` |
|---|---|---|
| Named | 200 | `"state": "ok", "parts": [["Lettuce", 60, true], ["", 40, false]]`: name (empty: seen, not recognised), whole percent, sure |
| Nothing could be named | 200 | `"state": "unknown", "parts": []` |
| No answer | 200 | `"state": "failed", "reason": "allowance"`, `"timeout"`, `"signin"` or `"model"` (any other error) |
| Wrong key; bad form; not a JPEG | 401; 400; 415 | `"error": "..."`; `row` and `photo` only with 415 |

The shares add up to 100. There are at most six parts; with more, the five largest stay and the rest becomes "Other".
Photos are handled one at a time. A second request waits, and its 80 seconds count from its arrival.
`GET /healthz` needs no key and says only that the service is up, not that Claude is signed in.

## Run

    docker build -f apps/kitchen_scale_recognition/Dockerfile -t kitchen-scale-recognition .    # from the repository root, arm64 only
    docker run --read-only --tmpfs /tmp:size=64m -p 127.0.0.1:8080:8080 -e KITCHEN_SCALE_KEY -e CLAUDE_CODE_OAUTH_TOKEN kitchen-scale-recognition

It runs as uid 10001, writes only to `/tmp` and needs no volume. The pod is described in `.infra-k8s/kitchen-scale-recognition.app.yaml`.

| Environment | Meaning |
|---|---|
| `KITCHEN_SCALE_KEY` | The caller's key. Without it the service does not start |
| `CLAUDE_CODE_OAUTH_TOKEN` | A token from `claude setup-token`. Only Claude Code reads it |
| `KITCHEN_SCALE_MODEL` | Claude's model, `sonnet` if not set |
| `KITCHEN_SCALE_ROUTE` | `claude-p` (default) or `codex-exec`. The image has no Codex, and that route has not been tried with a photo |
| `BIND`, `PORT` | `0.0.0.0` and `8080` in the image |

It does not start while `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_BASE_URL` is set.
It stops asking when 2% of the subscription's allowance is left. To learn that, it makes one tiny Claude call at most every 30 minutes, and only when a photo arrives.

## What it logs and what leaves it

- Log: one line per request with row, state, reason and duration. No photo, prompt or food name.
- Anthropic gets the photo, the grams, and the names, shares and grams of the earlier rows.
- The photo is a temporary file during the call and is deleted afterwards, also after an error. Claude is told to keep no session.

## Tests

    ./test.sh unit -- --cov-fail-under=0 -q tests/unit/test_kitchen_scale_recognition.py
