"""Attachment refs are client-supplied and must only ever resolve to the caller's run uploads
(s3://<runs bucket>/<draft>/inputs/<file>), never to ecosystem files, builder chats, guidance,
other runs, or another bucket. Offline (moto S3)."""
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "lambdas")))
sys.path.insert(0, os.path.dirname(__file__))
import auth  # noqa: E402
from test_run_authz import (  # noqa: E402,F401
    ECO_BUCKET, RUNS_BUCKET, SESSION, _ev, _load, _runs, _ws_ev, _ws_mod, s3,
)

GOOD = f"s3://{RUNS_BUCKET}/draft-1/inputs/a.txt"
LEGACY = f"s3://{RUNS_BUCKET}/legacy-1/inputs/a.txt"  # draft uploaded before uploader records existed


def _own(s3, draft, user):
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"{draft}/_uploader.json", Body=json.dumps({"user_id": user}).encode())

STOLEN = [
    f"s3://{ECO_BUCKET}/ecosystems/alice-private/files/offer-terms.txt",
    f"s3://{ECO_BUCKET}/ecosystems/_transcripts/alice-private.builder.json",
    f"s3://{RUNS_BUCKET}/guidance/alice-private.json",
    f"s3://{RUNS_BUCKET}/runs/{SESSION}/a1/output.txt",
    f"s3://{RUNS_BUCKET}/runs/inputs/x.txt",
    f"s3://{RUNS_BUCKET}/draft-1/inputs/../../runs/x/_owner.json",
    f"s3://{RUNS_BUCKET}/draft-1/inputs/sub/a.txt",
    f"s3://{RUNS_BUCKET}/draft-1/other/a.txt",
    f"s3://{RUNS_BUCKET}/draft-1/inputs/",
    f"s3://other-bucket/draft-1/inputs/a.txt",
    f"s3://{RUNS_BUCKET}",
    "draft-1/inputs/a.txt",
    "",
    None,
    123,
]


def test_attachment_location_accepts_only_run_uploads():
    assert auth.attachment_location(GOOD, RUNS_BUCKET) == (RUNS_BUCKET, "draft-1/inputs/a.txt")
    for ref in STOLEN:
        assert auth.attachment_location(ref, RUNS_BUCKET) is None, ref
    assert auth.attachment_location(GOOD, "") is None  # unconfigured bucket fails closed


def test_runs_api_attachment_route_does_not_sign_foreign_refs(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"mine")
    _own(s3, "draft-1", "alice")
    manifest = [{"name": "ok", "ref": GOOD}] + [{"name": f"x{i}", "ref": r} for i, r in enumerate(STOLEN)]
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/_attachments.json", Body=json.dumps(manifest).encode())
    admin = {"sub": "root", "cognito:groups": "admin"}

    def get(name):
        ev = _ev(admin, {"id": "alice-private", "execName": SESSION}, qs={"name": name},
                 path=f"/api/ecosystems/alice-private/runs/{SESSION}/attachment")
        return mod.handler(ev, None)

    ok = get("ok")
    assert ok["statusCode"] == 200 and RUNS_BUCKET in json.loads(ok["body"])["url"]
    for i, ref in enumerate(STOLEN):
        r = get(f"x{i}")
        assert r["statusCode"] == 404, (ref, r)


def test_ws_launch_rejects_foreign_attachment_refs(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    started = []
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: started.append(k) or {"executionArn": "arn:x"})
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "alice"})

    def launch(atts):
        return mod.on_launch("c1", _ws_ev("x", {"ecosystem_id": "alice-private", "mission": "m",
                                                  "token": "t", "attachments": atts}))

    for ref in STOLEN:
        assert launch([{"name": "a.txt", "ref": GOOD}, {"name": "x.txt", "ref": ref}])["statusCode"] == 400, ref
    assert launch("not-a-list")["statusCode"] == 400
    assert launch(["str"])["statusCode"] == 400
    assert started == []
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"hello")
    _own(s3, "draft-1", "alice")
    assert launch([{"name": "a.txt", "ref": GOOD}])["statusCode"] != 400
    assert launch([])["statusCode"] != 400


def test_ws_manifest_goes_to_runs_bucket_with_only_valid_refs(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: {"executionArn": "arn:x"})
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "alice"})
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"hello")
    _own(s3, "draft-1", "alice")
    mod.on_launch("c1", _ws_ev("x", {"ecosystem_id": "alice-private", "mission": "m", "token": "t",
                                       "attachments": [{"name": "a.txt", "ref": GOOD}]}))
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=RUNS_BUCKET, Prefix="runs/alice-private-")["Contents"]]
    man = [k for k in keys if k.endswith("_attachments.json")]
    assert len(man) == 1
    assert json.loads(s3.get_object(Bucket=RUNS_BUCKET, Key=man[0])["Body"].read()) == [{"name": "a.txt", "ref": GOOD}]


def test_attachment_block_ignores_foreign_refs(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    s3.put_object(Bucket=ECO_BUCKET, Key="ecosystems/alice-private/files/offer-terms.txt", Body=b"SECRET-TERMS")
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"my own note")
    block = mod._load_attachment_block([
        {"name": "offer.txt", "ref": f"s3://{ECO_BUCKET}/ecosystems/alice-private/files/offer-terms.txt"},
        {"name": "a.txt", "ref": GOOD}])
    assert "SECRET-TERMS" not in block and "offer.txt" not in block and "my own note" in block


@pytest.mark.parametrize("name", ["mission-console", "suggest-ecosystem"])
def test_mission_enrichment_ignores_foreign_refs(name, s3, monkeypatch):
    monkeypatch.setenv("CONNECTIONS_TABLE", "conns")
    mod = _load(name, monkeypatch)
    s3.put_object(Bucket=ECO_BUCKET, Key="ecosystems/alice-private/files/offer-terms.txt", Body=b"SECRET-TERMS")
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"my own note")
    out = mod._enrich_attachments([
        {"name": "offer.txt", "ref": f"s3://{ECO_BUCKET}/ecosystems/alice-private/files/offer-terms.txt"},
        {"name": "a.txt", "ref": GOOD}])
    assert "SECRET-TERMS" not in json.dumps(out)
    assert out[0]["ref"] == "" and "excerpt" not in out[0]
    assert out[1]["excerpt"] == "my own note"


# ── draft ownership ───────────────────────────────────────────────────────────

def _presign(mod, sub, draft, fname="a.txt", groups=""):
    ev = _ev({"sub": sub, "cognito:groups": groups}, body={"type": "run", "sessionId": draft, "filename": fname})
    return mod.handler(ev, None)


def test_presign_binds_draft_to_first_uploader(s3, monkeypatch):
    monkeypatch.setenv("RUNS_BUCKET", RUNS_BUCKET)
    mod = _load("presign-upload", monkeypatch)
    assert _presign(mod, "alice", "draft-1")["statusCode"] == 200
    assert _presign(mod, "alice", "draft-1", "b.txt")["statusCode"] == 200
    assert _presign(mod, "bob", "draft-1", "c.txt")["statusCode"] == 403
    assert _presign(mod, "root", "draft-1", "c.txt", groups="admin")["statusCode"] == 403
    rec = json.loads(s3.get_object(Bucket=RUNS_BUCKET, Key="draft-1/_uploader.json")["Body"].read())
    assert rec == {"user_id": "alice"}


def test_presign_refuses_to_claim_draft_that_already_has_files(s3, monkeypatch):
    monkeypatch.setenv("RUNS_BUCKET", RUNS_BUCKET)
    mod = _load("presign-upload", monkeypatch)
    s3.put_object(Bucket=RUNS_BUCKET, Key="legacy-1/inputs/a.txt", Body=b"old")
    assert _presign(mod, "mallory", "legacy-1")["statusCode"] == 403
    assert "legacy-1/_uploader.json" not in [o["Key"] for o in s3.list_objects_v2(Bucket=RUNS_BUCKET).get("Contents", [])]


def test_launch_requires_own_draft(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    started = []
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: started.append(k) or {"executionArn": "arn:x"})
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"alice note")
    _own(s3, "draft-1", "alice")
    s3.put_object(Bucket=ECO_BUCKET, Key="ecosystems/mallory-eco.yaml", Body=b"owner: mallory\necosystem:\n  name: M\nagents: []\n")

    def launch(sub, eco, ref, groups=None):
        monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": sub, **({"cognito:groups": groups} if groups else {})})
        return mod.on_launch("c1", _ws_ev("x", {"ecosystem_id": eco, "mission": "m", "token": "t",
                                                  "attachments": [{"name": "a.txt", "ref": ref}]}))

    # mallory owns her ecosystem but not alice's draft
    assert launch("mallory", "mallory-eco", GOOD)["statusCode"] == 403
    assert started == []
    assert launch("alice", "alice-private", GOOD)["statusCode"] != 403
    assert launch("root", "alice-private", GOOD, groups=["admin"])["statusCode"] != 403


def test_legacy_draft_usable_by_ecosystem_owner_or_admin_only(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: {"executionArn": "arn:x"})
    s3.put_object(Bucket=RUNS_BUCKET, Key="legacy-1/inputs/a.txt", Body=b"old")

    def launch(sub, eco, groups=None):
        monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": sub, **({"cognito:groups": groups} if groups else {})})
        return mod.on_launch("c1", _ws_ev("x", {"ecosystem_id": eco, "mission": "m", "token": "t",
                                                  "attachments": [{"name": "a.txt", "ref": LEGACY}]}))

    assert launch("alice", "alice-private")["statusCode"] != 403         # owner of the ecosystem
    assert launch("mallory", "platform-optimizer")["statusCode"] == 403   # not the owner
    assert launch("root", "platform-optimizer", groups=["admin"])["statusCode"] != 403


def test_runs_api_attachment_requires_draft_access(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    s3.put_object(Bucket=RUNS_BUCKET, Key="draft-1/inputs/a.txt", Body=b"mine")
    s3.put_object(Bucket=RUNS_BUCKET, Key="legacy-1/inputs/a.txt", Body=b"old")
    _own(s3, "draft-1", "bob")
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/_attachments.json",
                  Body=json.dumps([{"name": "new", "ref": GOOD}, {"name": "old", "ref": LEGACY}]).encode())
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/_owner.json", Body=b'{"user_id": "bob"}')

    def get(sub, name):
        ev = _ev({"sub": sub}, {"id": "alice-private", "execName": SESSION}, qs={"name": name},
                 path=f"/api/ecosystems/alice-private/runs/{SESSION}/attachment")
        return mod.handler(ev, None)["statusCode"]

    assert get("bob", "new") == 200      # launcher who uploaded the draft
    assert get("alice", "new") == 403    # ecosystem owner, but the draft is bob's
    assert get("alice", "old") == 200    # legacy draft: ecosystem owner
    assert get("bob", "old") == 403      # legacy draft: launcher who is not the owner


@pytest.mark.parametrize("name", ["mission-console", "suggest-ecosystem"])
def test_planner_gets_only_callers_drafts(name, s3, monkeypatch):
    monkeypatch.setenv("CONNECTIONS_TABLE", "conns")
    mod = _load(name, monkeypatch)
    _own(s3, "draft-1", "alice")
    seen = []
    monkeypatch.setattr(mod, "converse_mission", lambda h, m, ms, ec, atts: seen.append(atts) or {"reply": "ok"})
    mod_body = {"mode": "mission", "message": "hi", "attachments": [{"name": "a.txt", "ref": GOOD}]}

    def call(sub):
        return mod.handler({"body": json.dumps(mod_body), "requestContext": {"authorizer": {"claims": {"sub": sub}}}}, None)

    call("alice"); call("bob"); call("root")
    assert [len(a) for a in seen] == [1, 0, 0]
