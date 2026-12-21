"""Tests for scripts/backfill-ecosystem-owners.py (moto S3 + a fake AVP client)."""
import importlib.util
import os

import boto3
import pytest
import yaml
from moto import mock_aws

SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "backfill-ecosystem-owners.py"))
BUCKET = "amzn-s3-demo-backfill"


@pytest.fixture
def bf():
    spec = importlib.util.spec_from_file_location("backfill_owners", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakeAvp:
    def __init__(self, owners):  # {eco: sub}
        self.pol = {f"p-{e}": (s, e) for e, s in owners.items()}
        self.pol["p-share"] = ("bob", "shared-eco")

    def list_policies(self, **kw):
        out = []
        for pid, (sub, eco) in self.pol.items():
            d = f"Owner policy: user={sub} full access on {eco}" if pid != "p-share" else "share"
            out.append({"policyId": pid, "definition": {"static": {"description": d}}})
        return {"policies": out}

    def get_policy(self, policyStoreId, policyId):
        sub, eco = self.pol[policyId]
        return {"definition": {"static": {"statement":
                f'permit(principal == Tessera::User::"{sub}", action, resource == Tessera::Ecosystem::"{eco}");'}}}


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        put = lambda k, t: c.put_object(Bucket=BUCKET, Key=k, Body=t.encode())
        put("ecosystems/from-avp.yaml", "# my eco\necosystem:\n  name: A\nagents:\n  - id: x\n")
        put("ecosystems/from-snap.yaml", "---\necosystem:\n  name: B\nagents:\n  - id: x\n")
        put("ecosystems/_versions/from-snap-v1.yaml", "owner: carol\necosystem:\n  name: B\n")
        put("ecosystems/conflict.yaml", "ecosystem:\n  name: C\n")
        put("ecosystems/_versions/conflict-v1.yaml", "owner: dave\necosystem:\n  name: C\n")
        put("ecosystems/nobody.yaml", "ecosystem:\n  name: D\n")
        put("ecosystems/owned.yaml", "owner: erin\necosystem:\n  name: E\n")
        put("ecosystems/plat.yaml", "platform: true\necosystem:\n  name: P\n")
        put("ecosystems/from-avp/files/doc.yaml", "ecosystem: not-an-eco\n")
        yield c


def _status(rows):
    return {r["eco"]: r["status"] for r in rows}


def test_plan_classifies(bf, s3):
    rows = bf.plan(s3, FakeAvp({"from-avp": "alice", "conflict": "frank"}), BUCKET, "ps", {})
    assert _status(rows) == {"from-avp": "FIX", "from-snap": "FIX", "conflict": "CONFLICT", "nobody": "UNRESOLVED"}
    assert {r["eco"]: r["owner"] for r in rows}["from-avp"] == "alice"
    assert {r["eco"]: r["owner"] for r in rows}["from-snap"] == "carol"


def test_csv_override_resolves_conflict_and_unresolved(bf, s3):
    rows = bf.plan(s3, FakeAvp({"conflict": "frank"}), BUCKET, "ps", {"conflict": "gina", "nobody": "hal"})
    st = _status(rows)
    assert st["conflict"] == "FIX" and st["nobody"] == "FIX"


def test_apply_inserts_owner_preserving_text_and_backs_up(bf, s3, tmp_path):
    avp = FakeAvp({"from-avp": "alice", "conflict": "frank"})
    rows = bf.plan(s3, avp, BUCKET, "ps", {})
    assert bf.apply_fixes(s3, BUCKET, rows, str(tmp_path)) == 2
    assert "owner" not in yaml.safe_load(s3.get_object(Bucket=BUCKET, Key="ecosystems/conflict.yaml")["Body"].read())
    a = s3.get_object(Bucket=BUCKET, Key="ecosystems/from-avp.yaml")["Body"].read().decode()
    assert a == "owner: alice\n# my eco\necosystem:\n  name: A\nagents:\n  - id: x\n"
    b = s3.get_object(Bucket=BUCKET, Key="ecosystems/from-snap.yaml")["Body"].read().decode()
    assert b.startswith("---\nowner: carol\n") and yaml.safe_load(b)["owner"] == "carol"
    assert (tmp_path / "from-avp.yaml").read_text().startswith("# my eco")
    # untouched
    assert "owner" not in yaml.safe_load(s3.get_object(Bucket=BUCKET, Key="ecosystems/nobody.yaml")["Body"].read())
    # idempotent: a second plan has nothing left to fix
    assert [r for r in bf.plan(s3, avp, BUCKET, "ps", {}) if r["status"] == "FIX"] == []


def test_invalid_owner_value_is_not_written(bf, s3):
    rows = bf.plan(s3, None, BUCKET, "", {"nobody": 'x\nplatform: true'})
    assert _status(rows)["nobody"] == "SKIP"
