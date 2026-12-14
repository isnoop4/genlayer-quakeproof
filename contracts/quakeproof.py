# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""QuakeProof — consensus that a USGS earthquake had a claimed magnitude.

A claimant submits a USGS event id and a claimed magnitude (in tenths:
54 means M5.4). Anyone may then call verify: validators fetch the USGS
FDSN event record for that id and agree on the observation, and the
contract stores a verdict that is a deterministic function of what they
agreed on. No LLM is involved anywhere, and no money moves. The intended
user is a parametric disaster-aid or insurance trigger that needs an
agreed, auditable answer to "did USGS record this event at about this
magnitude?" before it pays out on its own rules.

  leader     fetches the USGS record and proposes the raw observation:
             the HTTP status, an outcome word, the observed magnitude in
             tenths, the place string, and the event time in epoch
             milliseconds. It has no verdict of its own to choose.
  validator  fetches the same URL itself and accepts only if the proposal
             is exactly the observation its own fetch gives. A fetch that
             fails on both sides is itself an agreed observation
             (status 0, outcome FETCH_FAILED).
  contract   after consensus, deterministic code computes the verdict from
             the accepted observation and stores it with the observation,
             so anyone can redo it:
               outcome FOUND and |observed - claimed| <= 1 -> CONFIRMED
               outcome FOUND and |observed - claimed| >  1 -> REFUTED
               outcome NOT_FOUND                           -> NOT_FOUND
               outcome NO_MAG or FETCH_FAILED              -> UNVERIFIABLE

The tolerance is one tenth of a magnitude unit: USGS revises magnitudes
as more station data arrives, and a claim that was right when written
should not flip because the catalogue moved M5.4 to M5.5.

USGS response shape, measured against the live API on 2026-12-14: a query
with eventid=<id> returns ONE GeoJSON Feature, with properties.mag at the
top level — not a FeatureCollection with features[0]. A search query
returns a FeatureCollection. This contract parses both shapes, so it
does not depend on which one USGS serves. An unknown event id answers
HTTP 404 with a plain-text body. properties.mag is a JSON float (or
null); it is converted to integer tenths inside the non-deterministic
block and never crosses the consensus boundary as a float, because
GenLayer's calldata encoding — which every non-deterministic result
passes through — supports None, booleans, integers, addresses, bytes,
strings, sequences and mappings, but NOT floats. The whole proposal is
integers and strings for the same reason.

A verification is a point-in-time fact about the USGS catalogue. It does
not prove the claimant was affected by the earthquake, that USGS's
magnitude is the "true" one (other agencies publish their own), or that
the catalogue will not revise the event later; a later verify() of the
same claim can legitimately store a different verdict.

State (all storage is TreeMap + JSON strings / u256):
  owner                 Address   deployer; may transfer ownership
  claim_count           u256      claim ids are 1..claim_count
  claims[id]            str       JSON claim (usgs_event_id,
                                  claimed_mag_x10, submitted_at)
  verification_count    u256      verification ids are 1..verification_count
  verifications[id]     str       JSON verification record (id, claim_id,
                                  usgs_event_id, claimed_mag_x10, verdict,
                                  outcome, status, observed_mag_x10,
                                  diff_x10, place, time_ms, verified_at)
"""
import datetime
import json

from genlayer import *


TOLERANCE_X10 = 1
MAG_ABSENT_X10 = -1000
MIN_MAG_X10 = -20
MAX_MAG_X10 = 120
MAX_EVENT_ID_LEN = 64
MAX_PLACE_LEN = 256
MIN_TIME_MS = -2208988800000   # 1900-01-01
MAX_TIME_MS = 4102444800000    # 2100-01-01
MAX_LIST = 100
OUTCOMES = ("FOUND", "NOT_FOUND", "NO_MAG", "FETCH_FAILED")


# ----------------------------------------------------------------------
# Pure helpers. No storage, no network: each is unit-tested on its own.
# ----------------------------------------------------------------------
def validate_event_id(event_id: str) -> str:
    """Check a USGS event id: 1-64 chars of letters, digits, '-' or '_'.
    Real ids look like 'us7000u61t'. The restricted alphabet is also what
    makes the id safe to put in the fetch URL exactly as validated."""
    if not isinstance(event_id, str):
        raise ValueError("usgs_event_id must be a string")
    text = event_id.strip()
    if len(text) < 1 or len(text) > MAX_EVENT_ID_LEN:
        raise ValueError("usgs_event_id must be 1-64 chars")
    for ch in text:
        if not (ch.isascii() and (ch.isalnum() or ch in "-_")):
            raise ValueError("usgs_event_id may only contain letters, digits, '-' and '_'")
    return text


def validate_claimed_mag_x10(claimed_mag_x10) -> int:
    """Check a claimed magnitude in tenths: a whole number 0..120
    (M0.0..M12.0). Negative magnitudes exist in the catalogue but are not
    a parametric-trigger claim, so they are not claimable here."""
    if isinstance(claimed_mag_x10, bool):
        raise ValueError("claimed_mag_x10 must be a whole number of tenths")
    try:
        value = int(claimed_mag_x10)
    except (TypeError, ValueError):
        raise ValueError("claimed_mag_x10 must be a whole number of tenths")
    if value < 0 or value > MAX_MAG_X10:
        raise ValueError("claimed_mag_x10 must be 0..120 (M0.0..M12.0)")
    return value


def build_usgs_url(event_id: str) -> str:
    """The one USGS FDSN URL a claim names: the GeoJSON record for one
    event id."""
    return ("https://earthquake.usgs.gov/fdsnws/event/1/query"
            "?format=geojson&eventid=" + validate_event_id(event_id))


def mag_to_x10(mag) -> int:
    """Convert a USGS magnitude (a JSON float, e.g. 5.4) to integer
    tenths, rounding half away from zero (Python's round() is banker's
    rounding and would turn 5.45 into 54). Raises ValueError on anything
    that is not a plausible magnitude."""
    if isinstance(mag, bool) or not isinstance(mag, (int, float)):
        raise ValueError("mag must be a number")
    scaled = float(mag) * 10.0
    if scaled >= 0:
        value = int(scaled + 0.5)
    else:
        value = -int(-scaled + 0.5)
    if value < MIN_MAG_X10 or value > MAX_MAG_X10:
        raise ValueError("mag out of range")
    return value


def compute_verdict(claimed_mag_x10: int, outcome: str, observed_mag_x10: int) -> str:
    """The verdict, as a pure function of the agreed observation and the
    claim, in integer arithmetic only. Nothing else enters into it: the
    same observation and claim always give the same verdict."""
    if outcome == "FOUND":
        if abs(int(observed_mag_x10) - int(claimed_mag_x10)) <= TOLERANCE_X10:
            return "CONFIRMED"
        return "REFUTED"
    if outcome == "NOT_FOUND":
        return "NOT_FOUND"
    return "UNVERIFIABLE"


def _failed(status: int, outcome: str) -> dict:
    return {"status": int(status), "outcome": outcome,
            "mag_x10": MAG_ABSENT_X10, "place": "", "time_ms": 0}


def _feature_properties(data):
    """The properties dict of the one event in a USGS response, or None
    if the response says there is no such event, or raises ValueError if
    the shape is not one USGS serves. Both shapes are handled: a single
    Feature (what eventid= returns) and a FeatureCollection (what a
    search returns)."""
    if not isinstance(data, dict):
        raise ValueError("not an object")
    if isinstance(data.get("properties"), dict):
        return data["properties"]
    features = data.get("features")
    if isinstance(features, list):
        if len(features) == 0:
            return None
        first = features[0]
        if isinstance(first, dict) and isinstance(first.get("properties"), dict):
            return first["properties"]
    raise ValueError("no properties")


def parse_event(status: int, body) -> dict:
    """Parse a USGS FDSN response into the observation. Integers and
    strings only: the observation crosses the consensus boundary, and
    GenLayer's calldata encoding has no float, so the magnitude is
    converted to tenths here.

    Outcomes: FOUND (event present, magnitude usable), NOT_FOUND (HTTP
    404, or a parsed response with no feature), NO_MAG (event present
    but USGS publishes no usable magnitude for it), FETCH_FAILED (any
    other status, or a body that does not parse). NO_MAG and
    FETCH_FAILED are deliberately not NOT_FOUND: "USGS has no magnitude
    yet" and "we could not reach USGS" must not be stored as "this
    earthquake does not exist"."""
    if status == 404:
        return _failed(status, "NOT_FOUND")
    if status != 200:
        return _failed(status, "FETCH_FAILED")
    try:
        if isinstance(body, bytes):
            text = body.decode("utf-8", "ignore")
        else:
            text = str(body)
        data = json.loads(text)
    except (ValueError, TypeError):
        return _failed(status, "FETCH_FAILED")
    try:
        props = _feature_properties(data)
    except ValueError:
        return _failed(status, "FETCH_FAILED")
    if props is None:
        return _failed(status, "NOT_FOUND")
    place = props.get("place")
    place = place[:MAX_PLACE_LEN] if isinstance(place, str) else ""
    time_ms = props.get("time")
    if isinstance(time_ms, bool) or not isinstance(time_ms, (int, float)):
        time_ms = 0
    else:
        time_ms = int(time_ms)
        if time_ms < MIN_TIME_MS or time_ms > MAX_TIME_MS:
            time_ms = 0
    try:
        mag_x10 = mag_to_x10(props.get("mag"))
    except ValueError:
        return {"status": int(status), "outcome": "NO_MAG",
                "mag_x10": MAG_ABSENT_X10, "place": place, "time_ms": time_ms}
    return {"status": int(status), "outcome": "FOUND", "mag_x10": mag_x10,
            "place": place, "time_ms": time_ms}


def fetch_event(url: str) -> dict:
    """Fetch one USGS event record. Any failure (network, DNS, timeout)
    is the agreed observation {status: 0, outcome: FETCH_FAILED, ...},
    never an exception: a failed fetch is an UNVERIFIABLE verdict, not
    a crash."""
    try:
        response = gl.nondet.web.get(url)
        status = int(response.status)
        return parse_event(status, response.body)
    except Exception:
        return _failed(0, "FETCH_FAILED")


def build_proposal(observation: dict) -> dict:
    """The one proposal that belongs to an observation: the observation
    itself, nothing chosen. Integers and strings only — no floats, which
    GenLayer's calldata encoding cannot carry."""
    return {
        "status": int(observation["status"]),
        "outcome": str(observation["outcome"]),
        "mag_x10": int(observation["mag_x10"]),
        "place": str(observation["place"]),
        "time_ms": int(observation["time_ms"]),
    }


def clean_proposal(raw) -> dict:
    """Check the shape of a proposal and return a plain copy, or None if
    it is not exactly {status, outcome, mag_x10, place, time_ms} with a
    plausible status, a known outcome, a magnitude of -1000 (absent) or
    -20..120 tenths, a place of at most 256 chars, and an event time in
    range. Floats are rejected: the observation is integers and strings
    only. FOUND must carry a real magnitude; every other outcome must
    carry the absent sentinel."""
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) != {"status", "outcome", "mag_x10", "place", "time_ms"}:
        return None
    status = raw["status"]
    if isinstance(status, bool) or not isinstance(status, int) or status < 0 or status > 999:
        return None
    outcome = raw["outcome"]
    if outcome not in OUTCOMES:
        return None
    mag_x10 = raw["mag_x10"]
    if isinstance(mag_x10, bool) or not isinstance(mag_x10, int):
        return None
    if outcome == "FOUND":
        if mag_x10 < MIN_MAG_X10 or mag_x10 > MAX_MAG_X10:
            return None
    elif mag_x10 != MAG_ABSENT_X10:
        return None
    place = raw["place"]
    if not isinstance(place, str) or len(place) > MAX_PLACE_LEN:
        return None
    time_ms = raw["time_ms"]
    if isinstance(time_ms, bool) or not isinstance(time_ms, int):
        return None
    if time_ms != 0 and (time_ms < MIN_TIME_MS or time_ms > MAX_TIME_MS):
        return None
    return {
        "status": int(status),
        "outcome": str(outcome),
        "mag_x10": int(mag_x10),
        "place": str(place),
        "time_ms": int(time_ms),
    }


def same_proposal(left, right) -> bool:
    """Exact equality of two proposals, key for key and type for type.
    Anything that cannot be written as JSON is unequal."""
    try:
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
    except (TypeError, ValueError):
        return False


def judge(leader, own_observation: dict) -> bool:
    """The validator's decision. `leader` is the leader's proposal,
    `own_observation` is what this validator fetched itself from the same
    URL. Accept only if the leader's proposal is exactly the observation
    my own fetch gives. A proposal that claims any other status, outcome,
    magnitude, place or time is rejected, and so is one that is malformed
    in any way."""
    lead = clean_proposal(leader)
    own = clean_proposal(own_observation)
    if lead is None or own is None:
        return False
    return same_proposal(lead, build_proposal(own))


def now_ts() -> int:
    """Transaction time as unix seconds (UTC). GenVM serves datetime.now()
    from the transaction's own datetime, so this is the same on every
    node; it is read only outside the non-deterministic block."""
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp())


class QuakeProof(gl.Contract):
    owner: Address
    claim_count: u256
    claims: TreeMap[u256, str]
    verification_count: u256
    verifications: TreeMap[u256, str]

    def __init__(self):
        self.owner = gl.message.sender_address
        self.claim_count = u256(0)
        self.verification_count = u256(0)

    # ------------------------------------------------------------------
    # Internal helpers (deterministic)
    # ------------------------------------------------------------------
    def _addr_key(self, addr) -> str:
        # The same address can arrive as an SDK Address, raw bytes or a
        # "0x..." string; compare on the lowercase hex of the 20 raw bytes.
        if isinstance(addr, str):
            return Address(addr).as_bytes.hex()
        raw = addr.as_bytes if hasattr(addr, "as_bytes") else bytes(addr)
        return raw.hex()

    def _only_owner(self) -> None:
        if self._addr_key(gl.message.sender_address) != self._addr_key(self.owner):
            raise gl.vm.UserError("Only owner")

    def _claim(self, claim_id) -> dict:
        raw = self.claims.get(u256(claim_id), "")
        if raw == "":
            raise gl.vm.UserError("Claim not found")
        return json.loads(raw)

    # ------------------------------------------------------------------
    # Anyone: submit a claim, then verify it against the USGS catalogue
    # ------------------------------------------------------------------
    @gl.public.write
    def submit_claim(self, usgs_event_id: str, claimed_mag_x10: u256) -> u256:
        """Submit one magnitude claim for one USGS event. Anyone may call
        this: submission is only a claim. What proves anything is a later
        verification, which means validators fetched the USGS record for
        this event id and agreed on the magnitude it carries."""
        try:
            event_id = validate_event_id(usgs_event_id)
            claimed = validate_claimed_mag_x10(claimed_mag_x10)
        except ValueError as err:
            raise gl.vm.UserError(str(err))
        claim_id = int(self.claim_count) + 1
        claim = {
            "id": claim_id,
            "usgs_event_id": event_id,
            "claimed_mag_x10": claimed,
            "submitted_at": now_ts(),
        }
        self.claims[u256(claim_id)] = json.dumps(claim)
        self.claim_count = u256(claim_id)
        return u256(claim_id)

    @gl.public.write
    def verify(self, claim_id: u256) -> u256:
        """Fetch the USGS record for the claim's event id, reach consensus
        on the observation, and store the verdict computed from it.
        Returns the new verification id. Reverts only on a malformed
        proposal or an unknown claim; a fetch that fails on every side is
        stored as UNVERIFIABLE, and an event USGS does not know is stored
        as NOT_FOUND."""
        claim = self._claim(claim_id)
        url = build_usgs_url(claim["usgs_event_id"])

        def leader() -> dict:
            return build_proposal(fetch_event(url))

        def validator(leader_result) -> bool:
            if not isinstance(leader_result, gl.vm.Return):
                return False
            try:
                own_observation = fetch_event(url)
            except Exception:
                return False
            return judge(leader_result.calldata, own_observation)

        proposal = gl.vm.run_nondet_unsafe(leader, validator)

        # From here on everything is deterministic and identical on all nodes.
        # The verdict is NOT taken from the proposal: it is recomputed here
        # from the accepted observation, and the proposal must match it exactly.
        observation = clean_proposal(proposal)
        if observation is None:
            raise gl.vm.UserError("Verify failed, malformed proposal")
        if not same_proposal(proposal, build_proposal(observation)):
            raise gl.vm.UserError("Verify failed, malformed proposal")
        claimed = int(claim["claimed_mag_x10"])
        verdict = compute_verdict(claimed, observation["outcome"],
                                  observation["mag_x10"])
        diff_x10 = (abs(observation["mag_x10"] - claimed)
                    if observation["outcome"] == "FOUND" else -1)

        verification_id = int(self.verification_count) + 1
        record = {
            "id": verification_id,
            "claim_id": int(claim_id),
            "usgs_event_id": claim["usgs_event_id"],
            "claimed_mag_x10": claimed,
            "verdict": verdict,
            "outcome": observation["outcome"],
            "status": observation["status"],
            "observed_mag_x10": observation["mag_x10"],
            "diff_x10": diff_x10,
            "place": observation["place"],
            "time_ms": observation["time_ms"],
            "verified_at": now_ts(),
        }
        self.verifications[u256(verification_id)] = json.dumps(record)
        self.verification_count = u256(verification_id)
        return u256(verification_id)

    @gl.public.write
    def transfer_ownership(self, new_owner: Address) -> None:
        self._only_owner()
        self.owner = Address("0x" + self._addr_key(new_owner))

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    @gl.public.view
    def get_claim(self, claim_id: u256) -> str:
        """One claim as JSON. Reverts if the claim does not exist."""
        return json.dumps(self._claim(claim_id))

    @gl.public.view
    def get_claim_count(self) -> u256:
        return self.claim_count

    @gl.public.view
    def get_verification(self, verification_id: u256) -> str:
        """One verification record as JSON, including the observation its
        verdict was computed from (outcome, status, observed magnitude,
        place, event time)."""
        raw = self.verifications.get(verification_id, "")
        if raw == "":
            raise gl.vm.UserError("Verification not found")
        return raw

    @gl.public.view
    def get_verification_count(self) -> u256:
        return self.verification_count

    @gl.public.view
    def list_verifications(self, limit: u256) -> str:
        """Up to `limit` most recent verification records (max 100),
        newest first, as JSON."""
        count = int(self.verification_count)
        wanted = min(int(limit), MAX_LIST, count)
        out = []
        for verification_id in range(count, count - wanted, -1):
            out.append(json.loads(self.verifications[u256(verification_id)]))
        return json.dumps(out)

    @gl.public.view
    def recompute_verdict(self, verification_id: u256) -> str:
        """Run compute_verdict() again on a stored verification's own
        observation and claim, and return the verdict that gives. It always
        equals the record's stored verdict; the view exists so a consumer
        or auditor can check that with one call instead of trusting it."""
        raw = self.verifications.get(verification_id, "")
        if raw == "":
            raise gl.vm.UserError("Verification not found")
        record = json.loads(raw)
        return compute_verdict(int(record["claimed_mag_x10"]),
                               str(record["outcome"]),
                               int(record["observed_mag_x10"]))

    @gl.public.view
    def get_owner(self) -> str:
        return "0x" + self._addr_key(self.owner)
