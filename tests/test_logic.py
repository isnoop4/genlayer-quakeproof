"""Logic tests for QuakeProof. Standard library only.

Run either way:
    python3 tests/test_logic.py
    python -m pytest tests/test_logic.py -v

These run the real contract source against tests/_stub_sdk.py, a small
stand-in for the GenLayer SDK. They check the contract's own logic. GenVM
behaviour is covered by tests/test_quakeproof.py (gltest direct mode).

Fixtures are the real USGS values seeded in data/seeds.json (event
us7000u61t, M5.4, "79 km ENE of Dingxi, China", read from the live API on
2026-12-14), in both response shapes USGS serves.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _stub_sdk  # noqa: E402

EVENT_ID = "us7000u61t"
PLACE = "79 km ENE of Dingxi, China"
TIME_MS = 1797196401074
# What eventid= actually returns: one GeoJSON Feature, properties at top.
FEATURE_BODY = json.dumps({
    "type": "Feature",
    "properties": {"mag": 5.4, "place": PLACE, "time": TIME_MS,
                   "status": "reviewed", "magType": "mww"},
    "id": EVENT_ID,
})
# What a search returns: a FeatureCollection.
COLLECTION_BODY = json.dumps({
    "type": "FeatureCollection",
    "features": [{"type": "Feature",
                  "properties": {"mag": 5.4, "place": PLACE, "time": TIME_MS},
                  "id": EVENT_ID}],
})
OWNER = _stub_sdk.Address(b"\x01" * 20)
STRANGER = _stub_sdk.Address(b"\x02" * 20)


def fresh():
    world = _stub_sdk.World()
    mod = _stub_sdk.load(world)
    world.sender = OWNER
    return world, mod, mod.QuakeProof()


def raises(fn, fragment=""):
    try:
        fn()
    except Exception as err:  # the stub's UserError, or ValueError for pure helpers
        assert fragment in str(err), "expected %r in %r" % (fragment, str(err))
        return True
    raise AssertionError("expected an error containing %r" % fragment)


# ---------------------------------------------------------------- pure helpers
def test_validate_event_id():
    _, mod, _ = fresh()
    v = mod.validate_event_id
    assert v(EVENT_ID) == EVENT_ID
    assert v("  us7000u61t ") == EVENT_ID
    assert v("x" * 64) == "x" * 64
    raises(lambda: v(""), "1-64")
    raises(lambda: v("x" * 65), "1-64")
    raises(lambda: v("us7000 u61t"), "letters")
    raises(lambda: v("us7000&format=xml"), "letters")
    raises(lambda: v(None), "string")


def test_validate_claimed_mag():
    _, mod, _ = fresh()
    v = mod.validate_claimed_mag_x10
    assert v(0) == 0 and v(54) == 54 and v(120) == 120
    for bad in (-1, 121):
        raises(lambda b=bad: v(b), "0..120")
    raises(lambda: v(True), "whole number")
    raises(lambda: v("54x"), "whole number")


def test_build_usgs_url():
    _, mod, _ = fresh()
    assert mod.build_usgs_url(EVENT_ID) == (
        "https://earthquake.usgs.gov/fdsnws/event/1/query"
        "?format=geojson&eventid=us7000u61t")
    raises(lambda: mod.build_usgs_url("a&b"), "letters")


def test_mag_to_x10():
    _, mod, _ = fresh()
    m = mod.mag_to_x10
    assert m(5.4) == 54
    assert m(5) == 50
    assert m(0.0) == 0
    assert m(-1.2) == -12
    assert m(5.45) == 55        # half away from zero, not banker's rounding
    assert m(-1.25) == -13
    for bad in (None, "5.4", True, 12.1, -2.1):
        raises(lambda b=bad: m(b))


def test_compute_verdict():
    _, mod, _ = fresh()
    c = mod.compute_verdict
    assert c(54, "FOUND", 54) == "CONFIRMED"
    assert c(54, "FOUND", 55) == "CONFIRMED"   # tolerance: one tenth
    assert c(54, "FOUND", 53) == "CONFIRMED"
    assert c(54, "FOUND", 56) == "REFUTED"
    assert c(74, "FOUND", 54) == "REFUTED"     # inflated claim
    assert c(54, "NOT_FOUND", -1000) == "NOT_FOUND"
    assert c(54, "NO_MAG", -1000) == "UNVERIFIABLE"
    assert c(54, "FETCH_FAILED", -1000) == "UNVERIFIABLE"


def test_parse_event_both_shapes():
    _, mod, _ = fresh()
    p = mod.parse_event
    expected = {"status": 200, "outcome": "FOUND", "mag_x10": 54,
                "place": PLACE, "time_ms": TIME_MS}
    assert p(200, FEATURE_BODY) == expected
    assert p(200, COLLECTION_BODY) == expected
    assert p(200, FEATURE_BODY.encode()) == expected


def test_parse_event_not_found_and_failures():
    _, mod, _ = fresh()
    p = mod.parse_event
    # unknown id: HTTP 404, plain-text body (measured live)
    assert p(404, "Error 404: Not Found")["outcome"] == "NOT_FOUND"
    # parsed response with no feature
    empty = json.dumps({"type": "FeatureCollection", "features": []})
    assert p(200, empty)["outcome"] == "NOT_FOUND"
    # event present, no magnitude published yet: NOT "does not exist"
    no_mag = json.dumps({"type": "Feature", "properties": {
        "mag": None, "place": PLACE, "time": TIME_MS}})
    out = p(200, no_mag)
    assert out["outcome"] == "NO_MAG" and out["place"] == PLACE
    # failures are FETCH_FAILED, never NOT_FOUND
    assert p(500, "boom")["outcome"] == "FETCH_FAILED"
    assert p(0, "")["outcome"] == "FETCH_FAILED"
    assert p(200, "not json")["outcome"] == "FETCH_FAILED"
    assert p(200, '{"type":"Feature"}')["outcome"] == "FETCH_FAILED"
    # unusable place/time degrade to audit blanks, magnitude still counts
    odd = json.dumps({"type": "Feature", "properties": {
        "mag": 6.1, "place": None, "time": "soon"}})
    out = p(200, odd)
    assert out == {"status": 200, "outcome": "FOUND", "mag_x10": 61,
                   "place": "", "time_ms": 0}


def test_build_and_clean_proposal():
    _, mod, _ = fresh()
    obs = {"status": 200, "outcome": "FOUND", "mag_x10": 54,
           "place": PLACE, "time_ms": TIME_MS}
    assert mod.build_proposal(obs) == obs
    assert mod.clean_proposal(dict(obs)) == obs
    failed = {"status": 0, "outcome": "FETCH_FAILED", "mag_x10": -1000,
              "place": "", "time_ms": 0}
    assert mod.clean_proposal(dict(failed)) == failed
    for bad in (
        None, "junk", [],
        dict(obs, extra=0),
        {k: v for k, v in obs.items() if k != "place"},
        dict(obs, status=True),                  # True is not 1
        dict(obs, status="200"),
        dict(obs, outcome="MAYBE"),
        dict(obs, mag_x10=5.4),                  # a float is not an integer
        dict(obs, mag_x10=-1000),                # FOUND needs a real magnitude
        dict(obs, mag_x10=121),
        dict(failed, mag_x10=54),                # absent outcome, present magnitude
        dict(obs, place="x" * 257),
        dict(obs, time_ms=TIME_MS + 10**13),
        dict(obs, time_ms=1.5),
    ):
        assert mod.clean_proposal(bad) is None, bad


def test_judge_accepts_only_the_exact_observation():
    _, mod, _ = fresh()
    own = {"status": 200, "outcome": "FOUND", "mag_x10": 54,
           "place": PLACE, "time_ms": TIME_MS}
    j = lambda leader: mod.judge(leader, own)  # noqa: E731
    assert j(dict(own)) is True
    assert j(dict(own, mag_x10=55)) is False
    assert j(dict(own, outcome="NOT_FOUND", mag_x10=-1000)) is False
    assert j(dict(own, place="Elsewhere")) is False
    assert j(dict(own, extra=0)) is False
    assert j("not a dict") is False
    assert j(None) is False
    failed = {"status": 0, "outcome": "FETCH_FAILED", "mag_x10": -1000,
              "place": "", "time_ms": 0}
    assert mod.judge(dict(failed), dict(failed)) is True
    assert mod.judge(dict(failed), dict(own)) is False


# ---------------------------------------------------------------- contract flow
def test_submit_and_views():
    world, mod, contract = fresh()
    assert contract.submit_claim(EVENT_ID, 54) == 1
    claim = json.loads(contract.get_claim(1))
    assert claim["usgs_event_id"] == EVENT_ID
    assert claim["claimed_mag_x10"] == 54
    assert isinstance(claim["submitted_at"], int)
    assert contract.get_claim_count() == 1
    assert contract.get_verification_count() == 0
    assert json.loads(contract.list_verifications(10)) == []
    assert contract.get_owner() == "0x" + "01" * 20
    raises(lambda: contract.get_claim(2), "not found")
    raises(lambda: contract.get_verification(1), "not found")
    raises(lambda: contract.submit_claim("bad id!", 54), "letters")
    raises(lambda: contract.submit_claim(EVENT_ID, 121), "0..120")
    assert contract.get_claim_count() == 1


def test_verify_confirmed_refuted_not_found():
    world, mod, contract = fresh()
    world.mock("eventid=" + EVENT_ID, 200, FEATURE_BODY)
    world.mock("eventid=zzfakequakeproof0000", 404, "Error 404: Not Found")

    contract.submit_claim(EVENT_ID, 54)
    contract.submit_claim(EVENT_ID, 74)          # inflated by 20 tenths
    contract.submit_claim("zzfakequakeproof0000", 54)

    world.sender = STRANGER                      # anyone may verify
    assert contract.verify(1) == 1
    record = json.loads(contract.get_verification(1))
    assert record["verdict"] == "CONFIRMED"
    assert record["observed_mag_x10"] == 54 and record["diff_x10"] == 0
    assert record["place"] == PLACE and record["time_ms"] == TIME_MS
    assert record["status"] == 200 and record["outcome"] == "FOUND"
    assert contract.recompute_verdict(1) == "CONFIRMED"
    assert world.run_validator() is True

    assert contract.verify(2) == 2
    record = json.loads(contract.get_verification(2))
    assert record["verdict"] == "REFUTED" and record["diff_x10"] == 20
    assert contract.recompute_verdict(2) == "REFUTED"

    assert contract.verify(3) == 3
    record = json.loads(contract.get_verification(3))
    assert record["verdict"] == "NOT_FOUND" and record["status"] == 404
    assert record["observed_mag_x10"] == -1000 and record["diff_x10"] == -1
    assert contract.recompute_verdict(3) == "NOT_FOUND"

    listed = json.loads(contract.list_verifications(10))
    assert [r["verdict"] for r in listed] == ["NOT_FOUND", "REFUTED", "CONFIRMED"]
    raises(lambda: contract.verify(99), "not found")


def test_verify_fetch_failure_is_unverifiable_not_not_found():
    world, mod, contract = fresh()
    world.fail("earthquake.usgs.gov")
    contract.submit_claim(EVENT_ID, 54)
    assert contract.verify(1) == 1
    record = json.loads(contract.get_verification(1))
    assert record["verdict"] == "UNVERIFIABLE"
    assert record["outcome"] == "FETCH_FAILED" and record["status"] == 0
    assert contract.recompute_verdict(1) == "UNVERIFIABLE"


def test_validator_rejects_a_changed_record():
    world, mod, contract = fresh()
    world.mock("eventid=" + EVENT_ID, 200, FEATURE_BODY)
    contract.submit_claim(EVENT_ID, 54)
    contract.verify(1)
    # USGS revised the magnitude between leader and validator fetches
    revised = json.dumps({"type": "Feature", "properties": {
        "mag": 5.6, "place": PLACE, "time": TIME_MS}})
    world.mock("eventid=" + EVENT_ID, 200, revised)
    assert world.run_validator() is False
    tampered = {"status": 200, "outcome": "FOUND", "mag_x10": 54,
                "place": PLACE, "time_ms": TIME_MS, "extra": "trust me"}
    assert world.run_validator(leader_result=tampered) is False


def test_ownership():
    world, mod, contract = fresh()
    world.sender = STRANGER
    raises(lambda: contract.transfer_ownership(STRANGER), "Only owner")
    world.sender = OWNER
    contract.transfer_ownership(STRANGER)
    assert contract.get_owner() == "0x" + "02" * 20


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(dict(globals()).items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as err:  # noqa: BLE001
                failures += 1
                print("FAIL", name, "-", err)
    raise SystemExit(1 if failures else 0)
