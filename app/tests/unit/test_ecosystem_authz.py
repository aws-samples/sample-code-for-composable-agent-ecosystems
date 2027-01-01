"""Owner-or-admin authorization on ecosystem control-plane Lambdas.

Covers apply-eco-patch, save-ecosystem /deploy (+ owner preservation on re-save),
ecosystem-files, presign-upload and list-agents. Offline (moto S3). Policy under test:
only the ecosystem owner or an admin may modify it; platform and ownerless ecosystems are
admin-only; internal Lambda-to-Lambda calls (no API Gateway requestContext) are trusted.
"""
import importlib.util
import json
import os
import sys

import boto3
import pytest
import yaml
from moto import mock_aws

LAMBDAS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "lambdas"))
BUCKET = "amzn-s3-demo-ecosystems-authz"

ALICE = {"sub": "alice"}
MALLORY = {"sub": "mallory"}
ADMIN = {"sub": "root", "cognito:groups": "admin"}

ECO_YAML = "owner: alice\necosystem:\n  name: Alice Private\nagents:\n  - id: a1\n    name: A1\n    prompt: original\n"


def _load(name, monkeypatch, extra_env=None):
    monkeypatch.setenv("ECOSYSTEMS_BUCKET", BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("SFN_ROLE_ARN", "arn:aws:iam::123456789012:role/test-sfn")
    monkeypatch.delenv("POLICY_STORE_ID", raising=False)
    for k, v in (extra_env or {}).items():
        monkeypatch.setenv(k, v)
    mod_name = f"handler_authz_{name.replace('-', '_')}"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, os.path.join(LAMBDAS, name, "handler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        c.put_object(Bucket=BUCKET, Key="ecosystems/alice-private.yaml", Body=ECO_YAML.encode())
        c.put_object(Bucket=BUCKET, Key="ecosystems/alice-private/files/memo.txt", Body=b"secret")
        yield c


def _ev(claims, body=None, path_params=None, method="POST", path="/"):
    return {
        "httpMethod": method,
        "path": path,
        "pathParameters": path_params or {},
        "body": json.dumps(body or {}),
        "requestContext": {"authorizer": {"claims": claims}},
    }


def _stored(s3):
    return yaml.safe_load(s3.get_object(Bucket=BUCKET, Key="ecosystems/alice-private.yaml")["Body"].read())


# ── apply-eco-patch ───────────────────────────────────────────────────────────

PATCH = "owner: mallory\necosystem:\n  name: Alice Private\nagents:\n  - id: a1\n    name: A1\n    prompt: ATTACKER-MARKER\n"


def _patch(mod, claims, yaml_text=PATCH):
    return mod.handler(_ev(claims, {"target_ecosystem_id": "alice-private", "new_yaml": yaml_text}), None)


def test_apply_patch_requires_auth(s3, monkeypatch):
    mod = _load("apply-eco-patch", monkeypatch)
    assert _patch(mod, {})["statusCode"] == 401


def test_apply_patch_denies_non_owner_and_leaves_yaml_untouched(s3, monkeypatch):
    mod = _load("apply-eco-patch", monkeypatch)
    assert _patch(mod, MALLORY)["statusCode"] == 403
    assert _stored(s3)["agents"][0]["prompt"] == "original"
    assert _stored(s3)["owner"] == "alice"


def test_apply_patch_owner_allowed_but_cannot_change_owner(s3, monkeypatch):
    mod = _load("apply-eco-patch", monkeypatch)
    monkeypatch.setattr(mod, "_trigger_asl_recompile", lambda eid: {"deployed": True})
    r = _patch(mod, ALICE)
    assert r["statusCode"] == 200
    stored = _stored(s3)
    assert stored["agents"][0]["prompt"] == "ATTACKER-MARKER"
    assert stored["owner"] == "alice"  # body tried to set mallory


def test_apply_patch_admin_allowed(s3, monkeypatch):
    mod = _load("apply-eco-patch", monkeypatch)
    monkeypatch.setattr(mod, "_trigger_asl_recompile", lambda eid: {"deployed": True})
    assert _patch(mod, ADMIN)["statusCode"] == 200
    assert _stored(s3)["owner"] == "alice"


def test_apply_patch_ownerless_is_admin_only(s3, monkeypatch):
    s3.put_object(Bucket=BUCKET, Key="ecosystems/alice-private.yaml",
                  Body=b"ecosystem:\n  name: x\nagents:\n  - id: a1\n")
    mod = _load("apply-eco-patch", monkeypatch)
    monkeypatch.setattr(mod, "_trigger_asl_recompile", lambda eid: {"deployed": True})
    assert _patch(mod, ALICE)["statusCode"] == 403
    assert _patch(mod, ADMIN)["statusCode"] == 200
    assert "owner" not in _stored(s3)


def test_apply_patch_rejects_path_like_target(s3, monkeypatch):
    mod = _load("apply-eco-patch", monkeypatch)
    r = mod.handler(_ev(ADMIN, {"target_ecosystem_id": "../x", "new_yaml": PATCH}), None)
    assert r["statusCode"] == 400


# ── save-ecosystem: /deploy gate + owner preservation ─────────────────────────

def _deploy_ev(claims):
    return {"pathParameters": {"id": "alice-private"}, "path": "/api/ecosystems/alice-private/deploy",
            "httpMethod": "POST", "body": "{}", "requestContext": {"authorizer": {"claims": claims}}}


def test_deploy_denies_non_owner(s3, monkeypatch):
    mod = _load("save-ecosystem", monkeypatch)
    monkeypatch.setattr(mod, "deploy_state_machine", lambda eid: mod.response({"deployed": True}))
    assert mod.handler(_deploy_ev(MALLORY), None)["statusCode"] == 403
    assert mod.handler(_deploy_ev({}), None)["statusCode"] == 401


def test_deploy_allows_owner_admin_and_internal_invoke(s3, monkeypatch):
    mod = _load("save-ecosystem", monkeypatch)
    monkeypatch.setattr(mod, "deploy_state_machine", lambda eid: mod.response({"deployed": True}))
    assert mod.handler(_deploy_ev(ALICE), None)["statusCode"] == 200
    assert mod.handler(_deploy_ev(ADMIN), None)["statusCode"] == 200
    internal = {"pathParameters": {"id": "alice-private"}, "path": "/api/ecosystems/alice-private/deploy",
                "httpMethod": "POST", "body": "{}"}
    assert mod.handler(internal, None)["statusCode"] == 200


def test_resave_without_owner_keeps_stored_owner(s3, monkeypatch):
    mod = _load("save-ecosystem", monkeypatch)
    body = {"yaml": "ecosystem:\n  name: Alice Private\nagents:\n  - id: a1\n    name: A1\n"}
    r = mod.handler({"pathParameters": {"id": "alice-private"}, "path": "/api/ecosystems/alice-private",
                     "httpMethod": "PUT", "body": json.dumps(body),
                     "requestContext": {"authorizer": {"claims": ALICE}}}, None)
    assert r["statusCode"] == 200, r
    assert _stored(s3)["owner"] == "alice"


# ── ecosystem-files ───────────────────────────────────────────────────────────

def _files_ev(claims, method, filename=None):
    pp = {"id": "alice-private"}
    if filename:
        pp["filename"] = filename
    return _ev(claims, {}, pp, method)


@pytest.mark.parametrize("method,filename", [("GET", None), ("PUT", "memo.txt"), ("DELETE", "memo.txt")])
def test_files_denied_for_non_owner(s3, monkeypatch, method, filename):
    mod = _load("ecosystem-files", monkeypatch)
    assert mod.handler(_files_ev(MALLORY, method, filename), None)["statusCode"] == 403
    assert mod.handler(_files_ev({}, method, filename), None)["statusCode"] == 401
    s3.head_object(Bucket=BUCKET, Key="ecosystems/alice-private/files/memo.txt")  # still there


def test_files_owner_and_admin_allowed(s3, monkeypatch):
    mod = _load("ecosystem-files", monkeypatch)
    assert mod.handler(_files_ev(ALICE, "GET"), None)["statusCode"] == 200
    assert mod.handler(_files_ev(ADMIN, "DELETE", "memo.txt"), None)["statusCode"] == 200


def test_files_unknown_ecosystem_404(s3, monkeypatch):
    mod = _load("ecosystem-files", monkeypatch)
    ev = _ev(ADMIN, {}, {"id": "nope"}, "GET")
    assert mod.handler(ev, None)["statusCode"] == 404


# ── presign-upload ────────────────────────────────────────────────────────────

def test_presign_ecosystem_upload_gated(s3, monkeypatch):
    mod = _load("presign-upload", monkeypatch, {"RUNS_BUCKET": "runs-bucket"})
    body = {"filename": "x.txt", "ecosystemId": "alice-private", "type": "ecosystem"}
    assert mod.handler(_ev(MALLORY, body), None)["statusCode"] == 403
    assert mod.handler(_ev({}, body), None)["statusCode"] == 401
    assert mod.handler(_ev(ALICE, body), None)["statusCode"] == 200
    assert mod.handler(_ev(ADMIN, body), None)["statusCode"] == 200


def test_presign_run_attachment_not_gated_by_ecosystem(s3, monkeypatch):
    s3.create_bucket(Bucket="runs-bucket")  # run uploads record the draft's uploader in the runs bucket
    mod = _load("presign-upload", monkeypatch, {"RUNS_BUCKET": "runs-bucket"})
    body = {"filename": "x.txt", "sessionId": "sess-1", "type": "run"}
    assert mod.handler(_ev(MALLORY, body), None)["statusCode"] == 200


# ── list-agents ───────────────────────────────────────────────────────────────

def test_list_agents_hides_other_users_private_ecosystems(s3, monkeypatch):
    s3.put_object(Bucket=BUCKET, Key="ecosystems/pub.yaml",
                  Body=b"platform: true\necosystem:\n  name: Pub\nagents:\n  - id: p1\n")
    s3.put_object(Bucket=BUCKET, Key="ecosystems/legacy.yaml",
                  Body=b"ecosystem:\n  name: Legacy\nagents:\n  - id: l1\n")
    mod = _load("list-agents", monkeypatch)

    def names(claims):
        r = mod.handler(_ev(claims, method="GET"), None)
        assert r["statusCode"] == 200
        return {a["ecosystem"] for a in json.loads(r["body"])}

    assert names(MALLORY) == {"Pub", "Legacy"}
    assert names(ALICE) == {"Pub", "Legacy", "Alice Private"}
    assert names(ADMIN) == {"Pub", "Legacy", "Alice Private"}
    assert mod.handler(_ev({}, method="GET"), None)["statusCode"] == 401


# ── ownerless ecosystems are admin-only everywhere in save-ecosystem ──────────

def test_ownerless_ecosystem_edit_and_promote_admin_only(s3, monkeypatch):
    s3.put_object(Bucket=BUCKET, Key="ecosystems/alice-private.yaml",
                  Body=b"ecosystem:\n  name: x\nagents:\n  - id: a1\n    name: A1\n")
    mod = _load("save-ecosystem", monkeypatch)

    def put(claims):
        return mod.handler({"pathParameters": {"id": "alice-private"}, "path": "/api/ecosystems/alice-private",
                            "httpMethod": "PUT", "body": json.dumps({"yaml": "ecosystem:\n  name: y\nagents:\n  - id: a1\n    name: A1\n"}),
                            "requestContext": {"authorizer": {"claims": claims}}}, None)

    assert put(ALICE)["statusCode"] == 403
    assert put(ADMIN)["statusCode"] == 200

    promote = {"pathParameters": {"id": "alice-private"}, "path": "/api/ecosystems/alice-private/deploy",
               "httpMethod": "POST", "body": json.dumps({"action": "promote_template", "agentId": "a1", "templateCss": "x{}"}),
               "requestContext": {"authorizer": {"claims": ALICE}}}
    assert mod.handler(promote, None)["statusCode"] == 403
