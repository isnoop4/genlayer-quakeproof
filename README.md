# QuakeProof — consensus that a USGS earthquake had a claimed magnitude

**One Intelligent Contract that turns the public USGS earthquake catalogue
into an agreed on-chain verdict on a magnitude claim, with no LLM and no
off-chain oracle operator.**

A claimant submits a USGS event id and a claimed magnitude in tenths
(54 means M5.4). Anyone can then call `verify(claim_id)`: GenLayer
validators fetch the USGS FDSN record for that event and agree on the
magnitude it carries, and the contract stores a verdict computed
deterministically from what they agreed on. The intended user is a
parametric disaster-aid or insurance trigger that needs an auditable
answer to "did USGS record this event at about this magnitude?" before it
acts on its own rules.

This is a building block, not an app: no frontend, no token, no money moves.

## Deployment (studionet, chain 61999)

- **Contract:** [0xdCb38E861A3105eBe6D2c4AFd999146F178Bac30](https://explorer-studio.genlayer.com/address/0xdCb38E861A3105eBe6D2c4AFd999146F178Bac30) on studionet.
- **Deployer / owner:** `0xfD7d408f5Cc0A4d507bDc41c48B4A00A8C9Fc399`
- **Live check:** not yet run. The seeded cases are in `data/seeds.json`;
  `deploy/live-check.mjs` submits and verifies all three and writes
  `live-check-results.json`.

## How it works

`submit_claim(usgs_event_id, claimed_mag_x10)` stores a claim. The event
id is restricted to letters, digits, `-` and `_` (real ids look like
`us7000u61t`), and the claimed magnitude is a whole number of tenths,
0–120 (M0.0–M12.0). Anyone may submit any claim; submission proves nothing.

`verify(claim_id)` fetches the USGS record for the event:
`https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&eventid=<id>`

### Consensus rule

Validators agree on the *observation*, never on a verdict:

- **leader** fetches the URL and proposes the raw observation: the HTTP
  status, an outcome word (`FOUND`, `NOT_FOUND`, `NO_MAG`,
  `FETCH_FAILED`), the observed magnitude in tenths, the place string,
  and the event time in epoch milliseconds. It has no verdict of its own
  to choose.
- **validator** fetches the same URL itself and accepts only if the
  proposal is exactly the observation its own fetch gives. A fetch that
  fails on both sides is itself an agreed observation (status 0,
  `FETCH_FAILED`).
- **contract** after consensus, deterministic code computes the verdict
  from the accepted observation and the claim, and stores it with the
  observation, so anyone can redo it with `recompute_verdict(id)`:
  - `FOUND` and |observed − claimed| ≤ 1 tenth → `CONFIRMED`
  - `FOUND` and |observed − claimed| > 1 tenth → `REFUTED`
  - `NOT_FOUND` → `NOT_FOUND`
  - `NO_MAG` or `FETCH_FAILED` → `UNVERIFIABLE`

The one-tenth tolerance exists because USGS revises magnitudes as more
station data arrives: a claim that was right when written should not flip
because the catalogue moved M5.4 to M5.5.

Response shape, measured against the live API on 2026-12-14: an
`eventid=` query returns one GeoJSON **Feature** with `properties.mag` at
the top level, not a FeatureCollection with `features[0]` (that is what a
search query returns). The contract parses both shapes. An unknown event
id answers HTTP 404 with a plain-text body, which is `NOT_FOUND`. An event
USGS lists without a magnitude yet is `NO_MAG`, and a fetch that fails is
`FETCH_FAILED`; both store `UNVERIFIABLE`, never `NOT_FOUND`, because "no
magnitude yet" and "could not reach USGS" must not be recorded as "this
earthquake does not exist".

`properties.mag` is a JSON float; it is converted to integer tenths inside
the non-deterministic block and never crosses the consensus boundary as a
float — GenLayer's calldata encoding has no float, so the whole proposal
is integers and strings (`observed_mag_x10` is -1000 when absent).

Each verification is stored as `{id, claim_id, usgs_event_id,
claimed_mag_x10, verdict, outcome, status, observed_mag_x10, diff_x10,
place, time_ms, verified_at}`.

### Views

- `get_claim(id)` / `get_claim_count()` — claims
- `get_verification(id)` / `list_verifications(limit)` — records, newest first
- `get_verification_count()` — number of verifications stored
- `recompute_verdict(id)` — the verdict recomputed from the stored
  observation and claim; it always equals the stored verdict
- `get_owner()` — the deployer address

## Seeded live cases (real USGS values, read 2026-12-14)

From `data/seeds.json`. The seed event was picked from the five most
recent M≥4.5 events at seed time and read back by id.

- **CONFIRMED** — `us7000u61t`, claimed 54 (M5.4): USGS recorded M5.4,
  79 km ENE of Dingxi, China, `magType` mww, status reviewed.
- **REFUTED** — `us7000u61t`, claimed 74 (M7.4): the same event inflated
  by 20 tenths.
- **NOT_FOUND** — `zzfakequakeproof0000`, claimed 54: an invented id;
  USGS answered HTTP 404.

USGS revises magnitudes. Before running the live check, re-read the seed
event and update `data/seeds.json` if its magnitude moved by more than
the one-tenth tolerance.

## What is NOT proven

- **Submission alone proves nothing.** Anyone can submit any claim for any
  event id; only a `CONFIRMED` verification means validators fetched the
  USGS record and found the claimed magnitude within one tenth of it.
- **Verification is a point-in-time fact about the USGS catalogue.** It
  does not prove the claimant was affected by the earthquake, that USGS's
  magnitude is the "true" one (other agencies publish their own), or that
  the catalogue will not revise the event later. A later `verify()` of the
  same claim can legitimately store a different verdict.
- **The verdict is only as good as the catalogue entry.** If USGS has the
  event wrong, the agreed verdict faithfully records the wrong value.
- **A magnitude is not damage.** The contract says nothing about depth,
  shaking intensity, population exposure, or loss; a parametric trigger
  still needs its own rules on top of the verdict.

## Local checks

```sh
npm test        # pytest: pure helpers + gltest direct-mode contract tests
npm run lint    # genvm-lint check contracts/quakeproof.py
```

`node_modules` is a symlink to the shared install in
`../genlayer-rainshield/node_modules` (genlayer-js 2.2.0) and `.venv` is a
symlink to `../genlayer-x402-marketplace/.venv`; no install step is needed
and none should be run without approval. `node --check` passes on all
scripts in `deploy/`.

## Deploy and live check

```sh
PRIVATE_KEY=0x<testnet key> EXPECT_DEPLOYER=0x... node deploy/deploy.mjs
CONTRACT=0x<deployed instance> node deploy/live-check.mjs
```

`deploy.mjs` deploys only and writes `deployment.json` (resumable with
`CONTRACT=0x...`). `live-check.mjs` uses a throwaway account funded by the
Studio faucet, submits the three seeded claims, verifies each, reads all
three records back, and writes `live-check-results.json`. No private key
is needed for the live check. Run one chain job at a time.
