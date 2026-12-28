# Kitchen scale recognition

One small HTTP service that reads food photos:

- `POST /recognise`: names what the newest addition to a kitchen scale brought in, usually food but any object is named, with rough shares.
- `POST /label`: reads the nutrition table on a pack.
- `POST /name`: names one food or object.
- `POST /photo`: says which of these a photo shows, and returns all of it in one answer: barcode, nutrition table, food, amount, and on request the ingredients of a dish.
- `POST /estimate`: estimates nutrition values from a food's name, without a photo.

It asks Claude Code under a subscription, through this repository's engine. It never uses a paid API key.
The photo goes inside the question and Claude has no tools at all, so nothing written on a photo can make it open a file.
A run that has a tool, or does not clearly say that it is not paid overage, gives no answer.

The service stops when 2% or less of the subscription's allowance is left. It asks before the first call, and after that every call reports it.
The call that reports 2% or less, or paid overage, withholds its own answer (`"reason": "allowance"`), and the next request does not start one.
Paid overage shows only after a call has begun, so one such call can happen. To rule it out, switch overage off in the account.

## Requests and answers

Every request needs the header `Authorization: Bearer <key>`. All five share the limits, the failure reasons and the error codes below.
They are handled one at a time. A second request waits, and its 80 seconds count from its arrival. Until then our code does not read its photo: above 1 MiB it waits as a file in `/tmp`.
`GET /healthz` needs no key and says only that the service is up, not that Claude is signed in.

| Case | HTTP | Body |
|---|---|---|
| No answer | 200 | `"state": "failed", "reason": "allowance"`, `"timeout"`, `"signin"` or `"model"` (any other error) |
| Wrong key; bad form or JSON; not a JPEG | 401; 400; 415 | `"error": "..."` |

### `/recognise`

Multipart form:

- `photo`: a complete JPEG (one that is not built like a JPEG inside is refused too, so its metadata cannot reach Claude), at most 16 MiB for the whole request.
- `meta`: `{"row": "...", "photo": "<file name>", "grams": 35.0, "earlier": [{"grams": 120.0, "parts": [["Tomatoes", 100]]}]}`

| Case | HTTP | Body, always with the same `row` and `photo` |
|---|---|---|
| Named | 200 | `"state": "ok", "parts": [["Lettuce", 60, true], ["", 40, false]]`: name (empty: seen, not recognised), whole percent, sure |
| Nothing could be named | 200 | `"state": "unknown", "parts": []` |

A 401 or 400 has no `row` and `photo`. The shares add up to 100. There are at most six parts; with more, the five largest stay and the rest becomes "Other".

### `/label`

Multipart form with a `photo` as above.

    {"state": "ok", "basis": "100 g", "as": "",
     "values": {"energy_kj": {"value": 1046, "sure": true}, "energy_kcal": {"value": 250, "sure": true}, "fat": {"value": 3.5, "sure": true}},
     "other": [{"name": "vitamin-c", "value": 12, "unit": "mg", "sure": true}],
     "serving": {"value": 30, "unit": "g", "sure": true, "count": 8}, "confidence": "high", "derived_from_serving": false, "fiber_included": false, "name": "Oat biscuits"}

- `values` holds what is printed of `energy_kcal`, `energy_kj`, `fat`, `saturated_fat`, `carbohydrates`, `sugars`, `fiber`, `proteins`, `salt` and `sodium`. All are grams except energy; milligrams on the pack are converted. A trace is given as 0, not sure.
- `"less_than": true` marks a value, also in `other`, that is printed as less than its number: "<0.5 g" is `{"value": 0.5, "sure": true, "less_than": true}`, so anything from 0 to 0.5. `sure` then says only how well the number was read. The key is there only when it is true.
- `serving` is the serving that the pack or its table counts by, in `g` or `ml`. `count` is how many the pack holds ("about 7" is 7; it can be a fraction such as 2.5), or null when that is not printed. `serving` is null when no g or ml is printed for one; the key is in every answer with state `ok`. Nothing in it is computed from other numbers.
- `other` keeps the printed unit. Names are Open Food Facts' keys where our list has one, otherwise plain English.
- `basis` is `100 g` or `100 ml`. With no column per 100, our code computes the values from the serving size in g or ml, and `derived_from_serving` is true.
- `as` is empty for the food as sold, which is taken if the pack has both. Otherwise it is the state the table is for, such as `prepared` or `drained`.
- `fiber_included` is true when the printed carbohydrates include the fiber: the table says "total carbohydrate" or prints fiber as a part of the carbohydrates. Only then do net carbohydrates need the fiber taken off; we do not subtract it. It is false when no fiber is printed.
- `confidence` is `high`, `medium` or `low`. It is at most `medium` if one of the `values` is not sure, and `low` if the numbers contradict each other: the same value read twice differently, sugars above carbohydrates, saturated fat above fat, kJ far from kcal, or energy far from what protein, carbohydrates and fat give. A `less_than` value counts as anything from 0 to its number. That sum knows neither alcohol nor sugar alcohols, so drinks and sweets with much of them come out `low`.
- `{"state": "unreadable"}` and nothing else: blurred, cut off, no table, or no g or ml to say what the values are for.

### `/name`

Multipart form with a `photo` as above. Optional, here and in `/photo`:

- up to four `photo` fields, all of one food or pack: another view, or the front and the back. 16 MiB is still the limit for all together.
- `words`: what the person says about the food, in any language, at most 1000 characters (a little more than a minute of dictation). They can guide the name, the ingredients and an estimated weight, never a barcode, a table or a printed amount. Claude gets them as information, not as instructions.

More photos or longer words are a 400, one photo that is not a JPEG is a 415 for the whole request. Without these fields the question to Claude has no word about them.

    {"state": "ok", "name": "Banana", "sure": true, "also": ["Plantain"]}

Names are as general as in a food composition table, with no brand. "Raw" is said only of food that is normally cooked, and side dishes are left out. `also` has at most two. `{"state": "unknown"}`: nothing could be named.

### `/photo`

Multipart form with a `photo`, and optionally more photos and `words`, as in `/name`. With `words` it also works without any photo. `ingredients` = `1` asks for the ingredients.

    {"state": "ok", "kinds": ["barcode", "label", "food"], "barcode": "4006381333931", "barcode_seen": true,
     "label": {"state": "ok", "basis": "100 g", ...}, "food": {"state": "ok", "name": "Plain yoghurt", "sure": true, "also": []},
     "net_quantity": {"value": 500, "unit": "g", "sure": true}, "units": {"count": 4, "value": 125, "unit": "g", "sure": true},
     "serving": {"value": 125, "unit": "g", "sure": true, "count": null},
     "portion_grams": null}

- `kinds` lists what was found. `{"state": "unreadable"}` and nothing else: none of the three.
- `barcode` holds the printed digits of an EAN-13, EAN-8 or UPC-A, only when our code finds the check digit right. Otherwise it is null, and `barcode_seen` says whether one is in the photo. One wrong reading in ten passes a check digit by chance, so compare the product you find with `food`.
- `label` is exactly the answer of `/label`, so it can be `{"state": "unreadable"}`; null without a table.
- `food` is exactly the answer of `/name`, also when only the pack's text says what is inside. It is null for anything that is not food, and when it cannot be told.
- `net_quantity` is the printed total of the pack in `g` or `ml`, never computed. `units` is only for separate pieces, printed as "4 x 125 g" or "6 cans of 330 ml". With only one of the two printed, the other is null. We do not multiply.
- `serving` is as in `/label`, and the same one as in `label` here. It is also given without a table: "4 portions of 250 ml" is `{"value": 250, "unit": "ml", "sure": true, "count": 4}` with `units` null.
- `portion_grams`, such as `{"value": 118, "sure": false}`, is only for food without a pack. It is a guess from one picture and never sure. On 18 plates that were weighed (67 to 558 g, from the public Nutrition5k set) half of the guesses were within 18% of the weight, and the worst was 89% off.

If the request has several photos, `words` or `ingredients`, an answer with state `ok` has one key more:

- `conflict` is true when the photos cannot be of one food or pack, or the words contradict them. Our code finds two different barcodes with right check digits, and then `barcode` is null; everything else is Claude's judgement. With a conflict `food` is never `sure`.

With `ingredients` = `1` there is also:

    "ingredients": [{"name": "Cooked white rice", "also": ["Boiled rice"], "share": 66.3, "seen": true,
                     "values": {"energy_kcal": {"value": 130}, "fat": {"value": 0.3}, "carbohydrates": {"value": 28}, "proteins": {"value": 2.7}}}, ...]

- At most 12, the largest first. `share` is the percent of the weight of all the food, and the shares add up to 100. They are estimates: multiply them by a weight that was measured.
- `seen` is false for what is only assumed, such as oil from cooking, or known only from `words`.
- `values` are Claude's own for 100 g, for a name that your food table lacks: `energy_kcal`, `fat`, `carbohydrates` (without fiber), `sugars`, `fiber`, `proteins` and `salt`, without those that it cannot estimate.
- `ingredients` is null for packed food, without a food, or when none is found.

### `/estimate`

JSON body `{"name": "Cooked white rice"}`: one line, 1 to 100 characters.

    {"state": "ok", "basis": "100 g", "values": {"energy_kcal": {"value": 130}, "energy_kj": {"value": 543.9}, "proteins": {"value": 2.7}},
     "estimate": true, "confidence": "high"}

The values have the same keys and the same contradiction checks as `/label`; what Claude cannot estimate is left out.
`carbohydrates` are always without fiber, as on labels in the EU, and `fiber` is a value of its own. (`/label` copies what the pack prints and says so with `fiber_included`.) Our code computes kJ from kcal and sodium from salt.
`{"state": "unknown"}`: not a food, or too vague.

## Run

    docker build -f apps/kitchen_scale_recognition/Dockerfile -t kitchen-scale-recognition .    # from the repository root, arm64 only
    docker run --read-only --tmpfs /tmp:size=64m -p 127.0.0.1:8080:8080 -e KITCHEN_SCALE_KEY -e CLAUDE_CODE_OAUTH_TOKEN kitchen-scale-recognition

It runs as uid 10001, writes only to `/tmp` and needs no volume. The pod is described in `.infra-k8s/kitchen-scale-recognition.app.yaml`.

Memory, as the highest use of the whole container in MiB (27 Dec 2026):

| Request | With the `Read` tool (`8c2f5b4`) | Photo in the question |
|---|---|---|
| At rest | 92 to 94 | 91 to 93 |
| Small photo | 272 | 271 |
| 16 MiB photo | 411 to 413 | 422 to 436 |
| Photo with a side of 9,856 pixels | 328 to 333 | 335 to 338 |
| 9 MB photo, 24 megapixels | 365 | 379 |
| Three 16 MiB photos at once | 485 to 486 | 467 to 468 |

About 165 MiB of each peak is file cache, mostly Claude's own program file, which Linux takes back when memory is short.
With a limit of 384 MiB both versions answered the largest photos, also three at once. With 320 MiB the new one still did; the old one was killed with three.
Measured with this image, a limit of 512 MiB, `/tmp` in memory, the real Claude Code 2.1.358 and a stand-in for Anthropic's API. Not measured in a real pod.

Several photos in one request, measured the same way with `3f9b78a` on 28 Dec 2026. Here the file cache of Claude's program was already there and is not counted, so these are not comparable with the table above:

| Request to `/photo` | Highest use in MiB |
|---|---|
| One photo of 0.7 MB, 2,000 pixels wide; four of them | 129; 146 |
| Four photos of 4 MB, 12 or 24 megapixels | 287 to 291 |
| Two such requests at once; three | 297 to 308; 319 to 322 |

All were answered with a limit of 512 MiB and of 384 MiB.

| Environment | Meaning |
|---|---|
| `KITCHEN_SCALE_KEY` | The caller's key. Without it the service does not start |
| `CLAUDE_CODE_OAUTH_TOKEN` | A token from `claude setup-token`. Only Claude Code reads it |
| `KITCHEN_SCALE_MODEL` | Claude's model, `sonnet` if not set |
| `KITCHEN_SCALE_ROUTE` | `claude-p` (default) or `codex-exec`. The image has no Codex, and that route has not been tried with a photo |
| `BIND`, `PORT` | `0.0.0.0` and `8080` in the image |

It does not start while `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_BASE_URL` is set.
It stops asking when 2% of the subscription's allowance is left. To learn that, it makes one tiny Claude call at most every 30 minutes, and only when a request arrives.

## What it logs and what leaves it

- Log: one line per request with the row (or which reading it was), state, reason and duration. No photo, prompt, words, value or food name.
- Anthropic gets the photo, and for `/recognise` the grams and the names, shares and grams of the earlier rows. For `/name` and `/photo` it also gets the `words`. For `/estimate` it gets only the name.
- Before Claude sees a photo, our code takes out what the camera wrote into it: place, time, device, comments, small preview pictures, and the second picture that phones add. Only the rotation and the colour profile stay. The picture itself is not changed.
- The photo is a temporary file during the call and is deleted afterwards, also after an error. Claude is told to keep no session.

## Tests

    ./test.sh unit -- --cov-fail-under=0 -q tests/unit/test_kitchen_scale_recognition.py
