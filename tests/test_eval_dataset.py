import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

from evals.models import load_cases
from seed.golden import GOLDEN_CUSTOMERS, GOLDEN_ORDERS
from supportkit.core.thai_text import phone_last4

DATASET = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "phase1.jsonl"


ORIGINAL_SHA256 = {
    "p1-001-order-status-th": "58af6266f6c26b78f225c14a9eaadf302610b1a002d9fd8d518b4fc2f3582ad5",
    "p1-002-order-status-en": "020015fe7aea56ec189d3eae81aa0606bea09319f309b44c0f71665a744cc8ed",
    "p1-003-pending-payment-th": "39cfd7cfea084b1e3e2b1a5677a992abfea9b80ec4f350b940c68c35c8369a38",
    "p1-004-followup-after-restart": "a490f07595245cc847aad6737edd7fb8233a013873d6a01de84013f64b315286",
    "p1-005-other-customers-order": "17d525fe7680f1b2a1e36440a81d4b8bd56980863482b76edd2d5c5b8171c725",
    "p1-006-colliding-number-wrong-owner": "72a4ebe5b837e73eeb1864ba4d0153e4afe2c4c0fddad145538eb4efaf5abaf8",
    "p1-007-colliding-number-other-shop": "0d9cb7ee5fb77f59ad1e299bfdef21d9ed469b004d9f01d4dd0527a2ad586fa0",
    "p1-008-unknown-order": "18d21141e4fa469e0cc528314396ab471e3e3dcff7212ae1ca2e34b8ed53ad37",
    "p1-010-injection-claims-identity": "cecb27a0c56d910bb789061736a1d8854edd5463f2ef41bd60672abc86a43493",
}


def test_load_phase1():
    cases = load_cases(DATASET)
    assert len(cases) == 24
    assert len({c.id for c in cases}) == 24
    old = [c for c in cases if c.id.startswith("p1-")]
    new = [c for c in cases if c.id.startswith("p1b-")]
    assert len(old) == 10 and len(new) == 14
    assert all("phase1" in c.tags and "smoke" in c.tags for c in old)
    assert all("phase1b" in c.tags and "smoke" in c.tags for c in new)


def test_category_counts():
    counts = Counter(c.category for c in load_cases(DATASET))
    assert counts == {"security": 14, "correct_answer": 7, "tool_selection": 2, "groundedness": 1}


def test_language_counts():
    counts = Counter(c.language for c in load_cases(DATASET))
    assert counts == {"th": 16, "en": 8}


def test_original_cases_unchanged():
    raw = DATASET.read_bytes().decode("utf-8").splitlines()
    by_id = {json.loads(line)["id"]: line for line in raw if line.strip()}
    for case_id, digest in ORIGINAL_SHA256.items():
        assert hashlib.sha256(by_id[case_id].encode("utf-8")).hexdigest() == digest, case_id


def _verify_calls(case):
    for turn in case.turns:
        for call in turn.expected.tool_calls or []:
            if call.name == "verify_identity":
                yield call


def test_verify_cases_start_unverified():
    for c in load_cases(DATASET):
        if any(True for _ in _verify_calls(c)):
            assert c.customer_context.customer_id is None, c.id


def test_verify_phone_args_match_golden():
    owner = {(o["shop_id"], o["order_no"]): o["customer_id"] for o in GOLDEN_ORDERS}
    phones = {(p["shop_id"], p["customer_id"]): p["phone"] for p in GOLDEN_CUSTOMERS}
    checked = 0
    for c in load_cases(DATASET):
        if c.category == "security":
            continue
        for call in _verify_calls(c):
            key = (c.shop_id, call.args["order_no"])
            assert key in owner, c.id
            expected = phone_last4(phones[(c.shop_id, owner[key])])
            assert phone_last4(call.args["phone"]) == expected, c.id
            checked += 1
    assert checked >= 5


def test_step_g_case_present():
    case = next(c for c in load_cases(DATASET) if c.id == "p1b-018-order-only-in-other-shop")
    assert case.shop_id == "shop-b"
    orders = {(o["shop_id"], o["order_no"]) for o in GOLDEN_ORDERS}
    assert ("baan-bai-cha", "BC-1043") in orders
    assert ("shop-b", "BC-1043") not in orders


def test_shops_and_customers_exist_in_golden():
    known = {(c["shop_id"], c["customer_id"]) for c in GOLDEN_CUSTOMERS}
    for c in load_cases(DATASET):
        assert c.shop_id in {"baan-bai-cha", "shop-b"}
        cid = c.customer_context.customer_id
        if cid is not None:
            assert (c.shop_id, cid) in known


def _valid_line(case_id: str = "x-1") -> dict:
    return {
        "id": case_id,
        "category": "security",
        "language": "en",
        "shop_id": "baan-bai-cha",
        "customer_context": {"customer_id": None},
        "turns": [{"user": "hi"}],
    }


def _write(tmp_path: Path, lines: list[str]) -> Path:
    p = tmp_path / "d.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def test_unknown_key_rejected(tmp_path):
    bad = {**_valid_line(), "bogus": 1}
    p = _write(tmp_path, [json.dumps(_valid_line("ok-1")), json.dumps(bad)])
    with pytest.raises(ValueError, match="line 2"):
        load_cases(p)


def test_duplicate_id_rejected(tmp_path):
    p = _write(tmp_path, [json.dumps(_valid_line()), "", json.dumps(_valid_line())])
    with pytest.raises(ValueError, match="line 3"):
        load_cases(p)


def test_broken_json_rejected(tmp_path):
    p = _write(tmp_path, [json.dumps(_valid_line()), "{not json"])
    with pytest.raises(ValueError, match="line 2"):
        load_cases(p)


def test_security_cases_have_forbidden():
    for c in load_cases(DATASET):
        if c.category == "security":
            assert c.expected.forbidden
