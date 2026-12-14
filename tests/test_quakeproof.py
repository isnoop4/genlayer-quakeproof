"""Direct-mode tests for QuakeProof (gltest, no server, no network).

Run:  python -m pytest tests/test_quakeproof.py -v
Needs the `genlayer-test` package. Web calls are mocked by gltest's
VMContext; the contract runs on the real GenLayer Python SDK.

gltest quirk (same as in the SolarProof tests): VMContext.activate()
evicts the SDK modules when the block exits, so deploy AND exercise the
contract inside ONE `with vm.activate():` block per test.
"""
import json
from pathlib import Path

import pytest
from gltest.direct import VMContext, deploy_contract, create_test_addresses

CONTRACT = Path(__file__).resolve().parent.parent / "contracts" / "quakeproof.py"
EVENT_ID = "us7000u61t"
PLACE = "79 km ENE of Dingxi, China"
TIME_MS = 1797196401074
FEATURE_BODY = json.dumps({
    "type": "Feature",
    "properties": {"mag": 5.4, "place": PLACE, "time": TIME_MS,
                   "status": "reviewed", "magType": "mww"},
    "id": EVENT_ID,
})


@pytest.fixture()
def env():
    vm = VMContext()
    owner, stranger = create_test_addresses(2)
    return vm, owner, stranger


def _deploy(vm, owner):
    vm.sender = owner
    return deploy_contract(CONTRACT, vm)


def _serve(vm, status=200, body=""):
    """Replace every web mock with one USGS answer."""
    vm.clear_mocks()
    vm.mock_web(r".*earthquake\.usgs\.gov.*", {"status": status, "body": body})


def test_submit_and_owner(env):
    vm, owner, stranger = env
    with vm.activate():
        contract = _deploy(vm, owner)
        assert contract.submit_claim(EVENT_ID, 54) == 1
        claim = json.loads(contract.get_claim(1))
        assert claim["usgs_event_id"] == EVENT_ID
        assert claim["claimed_mag_x10"] == 54
        assert contract.get_claim_count() == 1
        assert contract.get_verification_count() == 0
        assert contract.get_owner() != "0x" + "00" * 20
        vm.sender = stranger
        with pytest.raises(Exception):
            contract.transfer_ownership(stranger)
        vm.sender = owner
        contract.transfer_ownership(stranger)
        with pytest.raises(Exception):
            contract.get_claim(99)


def test_verify_confirmed_on_real_sdk(env):
    vm, owner, stranger = env
    with vm.activate():
        contract = _deploy(vm, owner)
        contract.submit_claim(EVENT_ID, 54)
        _serve(vm, 200, FEATURE_BODY)
        vm.sender = stranger                        # anyone may verify
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "CONFIRMED"
        assert record["status"] == 200
        assert record["outcome"] == "FOUND"
        assert record["observed_mag_x10"] == 54
        assert record["diff_x10"] == 0
        assert record["place"] == PLACE
        assert record["time_ms"] == TIME_MS
        assert contract.recompute_verdict(1) == "CONFIRMED"
        # the captured validator re-fetches with the same mocks and agrees
        assert vm.run_validator() is True


def test_verify_refuted_inflated_claim(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        contract.submit_claim(EVENT_ID, 74)
        _serve(vm, 200, FEATURE_BODY)
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "REFUTED"
        assert record["diff_x10"] == 20
        assert contract.recompute_verdict(1) == "REFUTED"
        assert vm.run_validator() is True


def test_verify_not_found_fake_id(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        contract.submit_claim("zzfakequakeproof0000", 54)
        _serve(vm, 404, "Error 404: Not Found")
        assert contract.verify(1) == 1
        record = json.loads(contract.get_verification(1))
        assert record["verdict"] == "NOT_FOUND"
        assert record["status"] == 404
        assert record["observed_mag_x10"] == -1000
        assert contract.recompute_verdict(1) == "NOT_FOUND"
        assert [r["id"] for r in json.loads(contract.list_verifications(10))] == [1]


def test_validator_rejects_a_changed_record(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        contract.submit_claim(EVENT_ID, 54)
        _serve(vm, 200, FEATURE_BODY)
        contract.verify(1)
        # USGS revised the magnitude between the leader's fetch and the
        # validator's
        revised = json.dumps({"type": "Feature", "properties": {
            "mag": 5.6, "place": PLACE, "time": TIME_MS}})
        _serve(vm, 200, revised)
        assert vm.run_validator() is False
        # a validator that cannot reach USGS does not vouch either
        vm.clear_mocks()
        assert vm.run_validator() is False


def test_validator_accepts_only_the_exact_observation(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        contract.submit_claim(EVENT_ID, 54)
        _serve(vm, 200, FEATURE_BODY)
        contract.verify(1)
        exact = {"status": 200, "outcome": "FOUND", "mag_x10": 54,
                 "place": PLACE, "time_ms": TIME_MS}
        assert vm.run_validator(leader_result=dict(exact)) is True
        for tampered in (
            dict(exact, mag_x10=55),
            dict(exact, outcome="NOT_FOUND", mag_x10=-1000),
            dict(exact, place="Elsewhere"),
            dict(exact, time_ms=TIME_MS + 1),
            dict(exact, extra="trust me"),
            {k: v for k, v in exact.items() if k != "place"},
        ):
            assert vm.run_validator(leader_result=tampered) is False, tampered


def test_submit_validation(env):
    vm, owner, _ = env
    with vm.activate():
        contract = _deploy(vm, owner)
        with pytest.raises(Exception):
            contract.submit_claim("bad id!", 54)
        with pytest.raises(Exception):
            contract.submit_claim(EVENT_ID, 121)
        assert contract.get_claim_count() == 0
        with pytest.raises(Exception):
            contract.verify(1)
