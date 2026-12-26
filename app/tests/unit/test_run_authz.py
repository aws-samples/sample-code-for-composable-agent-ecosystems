"""Owner/launcher/admin authorization on the run and ecosystem read/act Lambdas.

Covers run-artifact, runs-api, gate-decision, get-ecosystem, optimize-ecosystem and domains.
Offline (moto S3). Policy under test: a caller may act on a run if they are an admin, the
user who launched it (runs/<session>/_owner.json) or the owner of its ecosystem; platform and
ownerless ecosystems are admin-only (platform ecosystems are readable by anyone for
get-ecosystem); a run must belong to the ecosystem named in the URL.
"""
import importlib.util
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

LAMBDAS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "lambdas"))
ECO_BUCKET = "amzn-s3-demo-ecosystems-runauthz"
RUNS_BUCKET = "amzn-s3-demo-runs-runauthz"

ALICE = {"sub": "alice"}
BOB = {"sub": "bob"}
MALLORY = {"sub": "mallory"}
ADMIN = {"sub": "root", "cognito:groups": "admin"}

SESSION = "alice-private-0a1b2c3d"  # run of alice's ecosystem, launched by alice
BOB_SESSION = "platform-optimizer-1a2b3c4d"  # run of a platform ecosystem, launched by bob


def _load(name, monkeypatch):
    monkeypatch.setenv("ECOSYSTEMS_BUCKET", ECO_BUCKET)
    monkeypatch.setenv("TESSERA_RUNS_BUCKET", RUNS_BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("STATE_MACHINE_PREFIX", "tessera")
    monkeypatch.delenv("ATTENTION_TABLE", raising=False)
    mod_name = f"handler_runauthz_{name.replace('-', '_')}"
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, os.path.join(LAMBDAS, name, "handler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=ECO_BUCKET)
        c.create_bucket(Bucket=RUNS_BUCKET)
        c.put_object(Bucket=ECO_BUCKET, Key="ecosystems/alice-private.yaml",
                     Body=b"owner: alice\necosystem:\n  name: Alice\nagents: []\n")
        c.put_object(Bucket=ECO_BUCKET, Key="ecosystems/mallory-eco.yaml",
                     Body=b"owner: mallory\necosystem:\n  name: Mallory\nagents: []\n")
        c.put_object(Bucket=ECO_BUCKET, Key="ecosystems/legacy.yaml",
                     Body=b"ecosystem:\n  name: Legacy\nagents: []\n")
        c.put_object(Bucket=ECO_BUCKET, Key="ecosystems/platform-optimizer.yaml",
                     Body=b"platform: true\necosystem:\n  name: Optimizer\nagents: []\n")
        c.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/a1/output.txt", Body=b"alice secret")
        c.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{BOB_SESSION}/a1/output.txt", Body=b"bob optimizer")
        c.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{BOB_SESSION}/_owner.json", Body=b'{"user_id": "bob"}')
        yield c


def _ev(claims, path_params=None, body=None, method="GET", path="/", qs=None):
    ev = {
        "httpMethod": method, "path": path, "pathParameters": path_params or {},
        "queryStringParameters": qs, "body": json.dumps(body) if body is not None else None,
    }
    if claims is not None:
        ev["requestContext"] = {"authorizer": {"claims": claims}}
    return ev


# ── auth helpers ──────────────────────────────────────────────────────────────

def test_ecosystem_id_from_session():
    import auth
    assert auth.ecosystem_id_from_session("alice-private-0a1b2c3d") == "alice-private"
    assert auth.ecosystem_id_from_session("x-0a1b2c3d") == "x"
    for bad in ("", "nohex", "x-0A1B2C3D", "x-0a1b2c3", "../x-0a1b2c3d", "a/b-0a1b2c3d"):
        assert auth.ecosystem_id_from_session(bad) == ""


# ── run-artifact ──────────────────────────────────────────────────────────────

def _artifact(mod, claims, session=SESSION, key="a1/output.txt", method="GET", **kw):
    return mod.handler(_ev(claims, {"sessionId": session, "artifactKey": key}, method=method,
                           path=f"/api/runs/{session}/artifacts/{key}", **kw), None)


def test_run_artifact_requires_auth(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    assert _artifact(mod, None)["statusCode"] == 401


def test_run_artifact_denies_other_users_run(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    assert _artifact(mod, MALLORY)["statusCode"] == 403
    assert _artifact(mod, MALLORY, qs={"inline": "true"})["statusCode"] == 403
    bundle = mod.handler(_ev(MALLORY, {"sessionId": SESSION}, path=f"/api/runs/{SESSION}/bundle"), None)
    assert bundle["statusCode"] == 403


def test_run_artifact_denies_post_save_by_other_user(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    r = _artifact(mod, MALLORY, key="a1/report.html", method="POST", body={"html": "<p>x</p>"})
    assert r["statusCode"] == 403
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=RUNS_BUCKET, Prefix=f"runs/{SESSION}/").get("Contents", [])]
    assert keys == [f"runs/{SESSION}/a1/output.txt"]


def test_run_artifact_ecosystem_owner_launcher_and_admin_allowed(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    assert _artifact(mod, ALICE, qs={"inline": "true"})["statusCode"] == 200  # ecosystem owner
    assert _artifact(mod, ADMIN, qs={"inline": "true"})["statusCode"] == 200
    # bob launched a run of a platform ecosystem he does not own
    assert _artifact(mod, BOB, session=BOB_SESSION, qs={"inline": "true"})["statusCode"] == 200
    assert _artifact(mod, MALLORY, session=BOB_SESSION)["statusCode"] == 403


def test_run_artifact_platform_and_unknown_runs_admin_only(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    s3.put_object(Bucket=RUNS_BUCKET, Key="runs/platform-optimizer-ffffffff/a1/output.txt", Body=b"x")
    assert _artifact(mod, ALICE, session="platform-optimizer-ffffffff")["statusCode"] == 403  # no launcher marker
    assert _artifact(mod, ALICE, session="not-a-session")["statusCode"] == 403
    assert _artifact(mod, ALICE, session="ghost-eco-0a1b2c3d")["statusCode"] == 403  # ecosystem does not exist


# ── gate-decision ─────────────────────────────────────────────────────────────

def _gate(mod, claims, session=SESSION, body=None):
    return mod.handler(_ev(claims, {"sessionId": session}, body or {}, method="POST"), None)


def test_gate_decision_requires_auth(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    assert _gate(mod, None)["statusCode"] == 401


def test_gate_decision_denies_other_users_run(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    sent = []
    monkeypatch.setattr(mod.sfn, "send_task_success", lambda **k: sent.append(k))
    monkeypatch.setattr(mod.sfn, "send_task_failure", lambda **k: sent.append(k))
    body = {"task_token": "tok", "decision": "stop", "agent_id": "a1", "gate_type": "citation"}
    assert _gate(mod, MALLORY, body=body)["statusCode"] == 403
    assert _gate(mod, MALLORY, body={**body, "action": "chat"})["statusCode"] == 403
    assert _gate(mod, MALLORY, body={"action": "browser_login_open", "agent_id": "a1"})["statusCode"] == 403
    assert sent == []


def test_gate_decision_body_session_cannot_override_path(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    body = {"task_token": "tok", "decision": "stop", "agent_id": "a1", "session_id": SESSION}
    assert _gate(mod, MALLORY, session="mallory-eco-0a1b2c3d", body=body)["statusCode"] == 400
    assert _gate(mod, MALLORY, session=SESSION, body={**body, "session_id": "mallory-eco-0a1b2c3d"})["statusCode"] == 400


def test_gate_decision_owner_and_admin_pass_authz(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    # Authorized callers reach request validation (no task_token -> 400), not 401/403.
    for who in (ALICE, ADMIN):
        r = _gate(mod, who, body={"decision": "stop"})
        assert r["statusCode"] == 400 and "task_token" in r["body"]


# ── get-ecosystem ─────────────────────────────────────────────────────────────

def _get_eco(mod, claims, eco, qs=None):
    return mod.handler(_ev(claims, {"id": eco}, qs=qs), None)


def test_get_ecosystem_requires_auth(s3, monkeypatch):
    mod = _load("get-ecosystem", monkeypatch)
    assert _get_eco(mod, None, "alice-private")["statusCode"] == 401


def test_get_ecosystem_denies_non_owner_including_artifacts(s3, monkeypatch):
    mod = _load("get-ecosystem", monkeypatch)
    assert _get_eco(mod, MALLORY, "alice-private")["statusCode"] == 403
    assert _get_eco(mod, MALLORY, "alice-private", {"artifact": "scorecard"})["statusCode"] == 403
    assert _get_eco(mod, MALLORY, "alice-private", {"artifact": "golden_set"})["statusCode"] == 403
    assert _get_eco(mod, MALLORY, "legacy")["statusCode"] == 403  # ownerless: admin-only


def test_get_ecosystem_owner_admin_and_platform_allowed(s3, monkeypatch):
    mod = _load("get-ecosystem", monkeypatch)
    assert _get_eco(mod, ALICE, "alice-private")["statusCode"] == 200
    assert _get_eco(mod, ADMIN, "alice-private")["statusCode"] == 200
    assert _get_eco(mod, ADMIN, "legacy")["statusCode"] == 200
    assert _get_eco(mod, MALLORY, "platform-optimizer")["statusCode"] == 200
    assert _get_eco(mod, MALLORY, "nope")["statusCode"] == 404


# ── optimize-ecosystem ────────────────────────────────────────────────────────

def _optimize(mod, claims, target):
    return mod.handler(_ev(claims, body={"target_ecosystem_id": target}, method="POST"), None)


def test_optimize_requires_auth_and_denies_non_owner(s3, monkeypatch):
    mod = _load("optimize-ecosystem", monkeypatch)
    monkeypatch.setattr(mod, "_list_recent_executions", lambda *a, **k: pytest.fail("telemetry read before authz"))
    assert _optimize(mod, None, "alice-private")["statusCode"] == 401
    assert _optimize(mod, MALLORY, "alice-private")["statusCode"] == 403
    assert _optimize(mod, ALICE, "legacy")["statusCode"] == 403  # ownerless: admin-only
    assert _optimize(mod, MALLORY, "nope")["statusCode"] == 404


def test_optimize_owner_and_admin_pass_authz_and_launcher_recorded(s3, monkeypatch):
    mod = _load("optimize-ecosystem", monkeypatch)
    monkeypatch.setattr(mod, "_list_recent_executions", lambda *a, **k: [])
    for who in (ALICE, ADMIN):
        r = _optimize(mod, who, "alice-private")
        assert r["statusCode"] == 400 and "No run history" in r["body"]  # past authz

    monkeypatch.setattr(mod, "_list_recent_executions", lambda *a, **k: [{"executionArn": "x"}])
    monkeypatch.setattr(mod, "_bundle_run", lambda ex: {"agents": []})
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: {"executionArn": "arn:x"})
    r = _optimize(mod, ALICE, "alice-private")
    assert r["statusCode"] == 200
    sid = json.loads(r["body"])["session_id"]
    owner = json.loads(s3.get_object(Bucket=RUNS_BUCKET, Key=f"runs/{sid}/_owner.json")["Body"].read())
    assert owner == {"user_id": "alice"}


# ── runs-api ──────────────────────────────────────────────────────────────────

def _runs(mod, claims, eco, exec_name=None, tail=""):
    pp = {"id": eco}
    path = f"/api/ecosystems/{eco}/runs"
    if exec_name:
        pp["execName"] = exec_name
        path += f"/{exec_name}"
    return mod.handler(_ev(claims, pp, path=path + tail), None)


def test_runs_api_denies_non_owner_list_and_run_routes(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    assert _runs(mod, MALLORY, "alice-private")["statusCode"] == 403
    assert _runs(mod, MALLORY, "alice-private", SESSION, "/manifest")["statusCode"] == 403
    assert _runs(mod, MALLORY, "legacy")["statusCode"] == 403  # ownerless: admin-only (was open)
    assert _runs(mod, MALLORY, "ghost")["statusCode"] == 403  # unknown ecosystem


def test_runs_api_run_must_belong_to_ecosystem_in_url(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    # mallory owns mallory-eco but names alice's run under it
    r = _runs(mod, MALLORY, "mallory-eco", SESSION, "/attachment")
    assert r["statusCode"] == 403


def test_runs_api_owner_launcher_and_admin_pass_authz(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    monkeypatch.setattr(mod, "_manifest", lambda eco, ex: mod._resp(200, {"ok": True}))
    assert _runs(mod, ALICE, "alice-private", SESSION, "/manifest")["statusCode"] == 200
    assert _runs(mod, ADMIN, "alice-private", SESSION, "/manifest")["statusCode"] == 200
    assert _runs(mod, BOB, "platform-optimizer", BOB_SESSION, "/manifest")["statusCode"] == 200  # launcher
    assert _runs(mod, MALLORY, "platform-optimizer", BOB_SESSION, "/manifest")["statusCode"] == 403
    # bob launched a run but cannot list the platform ecosystem's runs
    assert _runs(mod, BOB, "platform-optimizer")["statusCode"] == 403


# ── domains ───────────────────────────────────────────────────────────────────

def _dom_ev(claims, route, dom_id, body):
    return _ev(claims, {"id": dom_id}, body, method="POST", path=f"/api/domains/{{id}}/{route}")


@pytest.fixture
def domains(s3, monkeypatch):
    mod = _load("domains", monkeypatch)
    s3.put_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml",
                  Body=b"domain: acme\nname: Acme\nowner: alice\ntaxonomy: []\n")
    s3.put_object(Bucket=ECO_BUCKET, Key="domains/seeded.yaml", Body=b"domain: seeded\nname: Seeded\ntaxonomy: []\n")
    return mod


def test_domains_post_requires_auth(domains):
    r = domains.handler(_dom_ev(None, "assign", "acme", {"ecosystem_id": "alice-private"}) | {"requestContext": {}}, None)
    assert r["statusCode"] == 401


def test_domains_assign_apply_require_ecosystem_ownership(domains, s3):
    for route in ("assign", "apply"):
        r = domains.handler(_dom_ev(MALLORY, route, "acme", {"ecosystem_id": "alice-private"}), None)
        assert r["statusCode"] == 403, route
    stored = s3.get_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml")["Body"].read().decode()
    assert "alice-private" not in stored  # no link written
    assert s3.get_object(Bucket=ECO_BUCKET, Key="ecosystems/alice-private.yaml")["Body"].read().startswith(b"owner: alice")


def test_domains_assign_owner_passes_authz(domains):
    r = domains.handler(_dom_ev(ALICE, "assign", "acme", {"ecosystem_id": "alice-private"}), None)
    assert r["statusCode"] == 200


def test_domains_ingest_is_owner_or_admin_only(domains, s3):
    body = {"ingest": {"sources": [{"id": "s"}]}}
    assert domains.handler(_dom_ev(MALLORY, "ingest", "acme", body), None)["statusCode"] == 403
    assert domains.handler(_dom_ev(ALICE, "ingest", "ghost", body), None)["statusCode"] == 404
    assert domains.handler(_dom_ev(ALICE, "ingest", "seeded", body), None)["statusCode"] == 403  # ownerless
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=ECO_BUCKET, Prefix="domains/").get("Contents", [])]
    assert "domains/acme/catalog.yaml" not in keys
    assert domains.handler(_dom_ev(ALICE, "ingest", "acme", body), None)["statusCode"] == 200
    assert domains.handler(_dom_ev(ADMIN, "ingest", "seeded", body), None)["statusCode"] == 200


def test_domains_ownerless_save_is_admin_only(domains):
    save = lambda who: domains.handler(_ev(who, body={"id": "seeded", "name": "Hijacked"}, method="POST", path="/api/domains"), None)  # noqa: E731
    assert save(MALLORY)["statusCode"] == 403
    assert save(ADMIN)["statusCode"] == 200


def test_domains_internal_invoke_is_trusted(domains):
    # No requestContext = Lambda-to-Lambda invoke (IAM-authenticated), as used for internal calls.
    ev = _dom_ev(None, "assign", "acme", {"ecosystem_id": "alice-private"})
    assert domains.handler(ev, None)["statusCode"] == 200


# ── runs-api: prefix listing, domains: identity on recompile ─────────────────

def test_runs_api_quorum_history_excludes_sibling_ecosystem_prefix(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    for sid in ("alice-private-0a1b2c3d", "alice-private-extra-0a1b2c3d"):
        s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{sid}/_run_config.json", Body=b"{}")
    names = [r["name"] for r in json.loads(mod._list_quorum_runs_from_s3("alice-private")["body"])["executions"]]
    assert names == ["alice-private-0a1b2c3d"]


def test_domains_apply_recompile_carries_caller_identity(domains, s3, monkeypatch):
    pytest.importorskip("ruamel.yaml")
    s3.put_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml",
                  Body=b"domain: acme\nname: Acme\nowner: alice\ntaxonomy: []\n")
    monkeypatch.setattr(domains, "SAVE_FN", "save-fn")
    sent = []

    class _P:
        def read(self):
            return b"{}"
    monkeypatch.setattr(domains._lambda, "invoke", lambda **k: sent.append(json.loads(k["Payload"])) or {"Payload": _P()})
    r = domains.handler(_dom_ev(ALICE, "apply", "acme", {"ecosystem_id": "alice-private"}), None)
    assert r["statusCode"] == 200
    assert sent[0]["requestContext"]["authorizer"]["claims"]["sub"] == "alice"


# ── websocket (launch / register / quorum / chat), chat REST, export ─────────

def _ws_mod(monkeypatch):
    monkeypatch.setenv("CONNECTIONS_TABLE", "conns")
    monkeypatch.setenv("TESSERA_AGENT_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/x")
    monkeypatch.setenv("QUORUM_RUN_FUNCTION", "quorum-fn")
    monkeypatch.setenv("CHAT_FUNCTION", "chat-fn")
    mod = _load("websocket", monkeypatch)
    dyn = boto3.resource("dynamodb", region_name="us-east-1")
    dyn.create_table(TableName="conns", KeySchema=[{"AttributeName": "connectionId", "KeyType": "HASH"}],
                     AttributeDefinitions=[{"AttributeName": "connectionId", "AttributeType": "S"}],
                     BillingMode="PAY_PER_REQUEST")
    mod.connections_table = dyn.Table("conns")
    monkeypatch.setattr(mod, "push_event", lambda *a, **k: None)
    return mod


def _ws_ev(sub, body, groups=""):
    ctx = {"sub": sub, "groups": groups} if sub else {}
    return {"requestContext": {"authorizer": ctx, "connectionId": "c1", "domainName": "d", "stage": "dev"},
            "body": json.dumps(body)}


def _sessions(mod):
    item = mod.connections_table.get_item(Key={"connectionId": "c1"}).get("Item", {})
    return item.get("sessionIds") or set()


def test_ws_register_requires_run_access(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    reg = lambda who, **kw: mod.on_register("c1", _ws_ev(who, {"clientId": "x", "sessionId": SESSION}, **kw))  # noqa: E731
    assert reg(None)["statusCode"] == 401
    assert reg("mallory")["statusCode"] == 403
    assert SESSION not in _sessions(mod)
    assert reg("alice")["statusCode"] == 200
    assert SESSION in _sessions(mod)
    # a clientId-only register (no session) needs no run access
    assert mod.on_register("c1", _ws_ev("mallory", {"clientId": "x"}))["statusCode"] == 200
    assert reg("root", groups="admin")["statusCode"] == 200


def test_ws_quorum_requires_run_access_and_fails_closed(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    invoked = []
    monkeypatch.setattr(mod.boto3, "client", lambda *a, **k: type("L", (), {"invoke": lambda self, **kw: invoked.append(kw)})())
    mod.on_register("c1", _ws_ev("alice", {"clientId": "x", "sessionId": SESSION}))
    q = lambda who: mod.on_quorum("c1", _ws_ev(who, {"session_id": SESSION, "command": "sync"}))  # noqa: E731
    assert q("mallory")["statusCode"] == 403 and invoked == []
    assert q(None)["statusCode"] == 401
    assert q("alice")["statusCode"] == 200 and len(invoked) == 1
    monkeypatch.setattr(mod.connections_table, "get_item", lambda **k: (_ for _ in ()).throw(RuntimeError("ddb down")))
    assert q("alice")["statusCode"] == 500  # was fail-open


def test_ws_chat_requires_run_access(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    invoked = []
    monkeypatch.setattr(mod.boto3, "client", lambda *a, **k: type("L", (), {"invoke": lambda self, **kw: invoked.append(kw)})())
    ev = _ws_ev("x", {"question": "q", "session_id": SESSION, "token": "t"})
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "mallory"})
    assert mod.on_chat("c1", ev)["statusCode"] == 403 and invoked == []
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "alice"})
    assert mod.on_chat("c1", ev)["statusCode"] == 200 and len(invoked) == 1


def test_ws_launch_requires_ecosystem_access(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    started = []
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: started.append(k) or {"executionArn": "arn:x"})
    launch = lambda who, eco: mod.on_launch("c1", _ws_ev("x", {"ecosystem_id": eco, "mission": "m", "token": "t"}))  # noqa: E731
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "mallory"})
    assert launch("mallory", "alice-private")["statusCode"] == 403
    assert launch("mallory", "legacy")["statusCode"] == 403  # ownerless: admin-only
    assert launch("mallory", "nope")["statusCode"] == 404
    assert launch("mallory", "../alice-private")["statusCode"] == 404
    assert started == []
    assert launch("mallory", "platform-optimizer")["statusCode"] != 403  # platform: any user
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "alice"})
    assert launch("alice", "alice-private")["statusCode"] != 403
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "root", "cognito:groups": ["admin"]})
    assert launch("root", "legacy")["statusCode"] != 403


def test_ws_authorizer_surfaces_groups(monkeypatch):
    mod = _load("ws-authorizer", monkeypatch)
    monkeypatch.setattr(mod, "_verify_jwt", lambda t: {"sub": "root", "cognito:groups": ["admin", "ops"]})
    out = mod.handler({"queryStringParameters": {"token": "t"}, "methodArn": "arn"}, None)
    assert out["context"] == {"sub": "root", "groups": "admin,ops"}


def test_chat_rest_requires_run_access(s3, monkeypatch):
    real_client = boto3.client  # the pinned botocore predates the bedrock-agentcore service model
    monkeypatch.setattr(boto3, "client", lambda svc, *a, **k: type("Stub", (), {"__getattr__": lambda self, n: (lambda *a, **k: {})})()
                        if svc == "bedrock-agentcore" else real_client(svc, *a, **k))
    mod = _load("chat", monkeypatch)
    monkeypatch.setattr(boto3, "client", real_client)
    call = lambda who: mod.handler(_ev(who, {"sessionId": SESSION}, {"action": "load"}, method="POST"), None)  # noqa: E731
    assert call(None)["statusCode"] == 401
    assert call(MALLORY)["statusCode"] == 403
    monkeypatch.setattr(mod, "_load_chat_history", lambda *a, **k: [])
    monkeypatch.setattr(mod, "_load_ecosystem_agents", lambda *a, **k: [])
    assert call(ALICE)["statusCode"] == 200


def test_export_restricted_mode_is_fail_closed_for_ownerless(s3, monkeypatch):
    monkeypatch.setenv("EXPORT_BUCKET", "amzn-s3-demo-export-runauthz")
    monkeypatch.setenv("EXPORT_REQUIRE_OWNER", "true")
    mod = _load("export-ecosystem", monkeypatch)
    s3.put_object(Bucket=ECO_BUCKET, Key="ecosystems/legacy.yaml", Body=b"ecosystem:\n  name: L\nagents:\n  - id: a\n")
    r = mod.handler(_ev(MALLORY, {"id": "legacy"}, method="POST"), None)
    assert r["statusCode"] == 403


# ── follow-up review fixes ────────────────────────────────────────────────────

EVAL_SESSION = "eval-alice-private-20260101T000000Z-abc123"


def test_session_parsing_does_not_derive_ecosystem_from_eval_names():
    import auth
    assert auth.ecosystem_id_from_session("x-0a1b2c3d\n") == ""
    # eval names truncate the ecosystem id, so it is never parsed out of them
    assert auth.ecosystem_id_from_session(EVAL_SESSION) == ""


def _put_marker(s3, session, user, eco=None):
    rec = {"user_id": user, **({"ecosystem_id": eco} if eco else {})}
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{session}/_owner.json", Body=json.dumps(rec).encode())


def test_eval_run_access_goes_through_launcher_record(s3, monkeypatch):
    import auth
    owner, other = {"user_id": "alice", "groups": []}, {"user_id": "mallory", "groups": []}
    args = (s3, ECO_BUCKET, RUNS_BUCKET, EVAL_SESSION)
    # no record: admin-only (no ecosystem can be derived from the truncated name)
    assert auth.can_access_run(owner, *args, expected_eco_id="alice-private") is False
    _put_marker(s3, EVAL_SESSION, "alice", "alice-private")
    assert auth.can_access_run(owner, *args, expected_eco_id="alice-private") is True
    assert auth.can_access_run(other, *args, expected_eco_id="alice-private") is False
    assert auth.can_access_run(owner, *args, expected_eco_id="mallory-eco") is False  # record binds the ecosystem
    # a non-launcher who owns the recorded ecosystem is allowed
    _put_marker(s3, EVAL_SESSION, "bob", "alice-private")
    assert auth.can_access_run(owner, *args) is True
    assert auth.can_access_run(other, *args) is False


def test_eval_run_with_long_ecosystem_id(s3):
    import auth
    long_id = "a" * 45
    s3.put_object(Bucket=ECO_BUCKET, Key=f"ecosystems/{long_id}.yaml", Body=b"owner: alice\necosystem:\n  name: L\nagents: []\n")
    sess = f"eval-{long_id[:40]}-20260101T000000Z-abc123"
    _put_marker(s3, sess, "bob", long_id)
    owner, other = {"user_id": "alice", "groups": []}, {"user_id": "mallory", "groups": []}
    assert auth.can_access_run(owner, s3, ECO_BUCKET, RUNS_BUCKET, sess, expected_eco_id=long_id) is True
    assert auth.can_access_run(other, s3, ECO_BUCKET, RUNS_BUCKET, sess, expected_eco_id=long_id) is False
    # a different ecosystem sharing the 40-char prefix cannot claim it
    sibling = "a" * 40 + "zzzzz"
    assert auth.can_access_run(owner, s3, ECO_BUCKET, RUNS_BUCKET, sess, expected_eco_id=sibling) is False


def test_runs_api_eval_route_and_launch_records_owner(s3, monkeypatch):
    mod = _load("runs-api", monkeypatch)
    monkeypatch.setattr(mod, "_manifest", lambda eco, ex: mod._resp(200, {"ok": True}))
    _put_marker(s3, EVAL_SESSION, "alice", "alice-private")
    assert _runs(mod, ALICE, "alice-private", EVAL_SESSION, "/manifest")["statusCode"] == 200
    assert _runs(mod, MALLORY, "alice-private", EVAL_SESSION, "/manifest")["statusCode"] == 403
    monkeypatch.setattr(mod, "_eval_state_machine_arn", lambda eco: "arn:aws:states:us-east-1:123456789012:stateMachine:x")
    monkeypatch.setattr(mod.sfn, "start_execution", lambda **k: {"executionArn": "arn:x"})
    r = mod._eval_launch("alice-private", {}, {"user_id": "alice", "groups": []})
    name = json.loads(r["body"])["exec_name"]
    rec = json.loads(s3.get_object(Bucket=RUNS_BUCKET, Key=f"runs/{name}/_owner.json")["Body"].read())
    assert rec == {"user_id": "alice", "ecosystem_id": "alice-private"}


def test_single_tenant_allows_authenticated_operator(s3, monkeypatch):
    import auth
    user = {"user_id": "solo-operator", "groups": []}
    assert auth.can_access_run(user, s3, ECO_BUCKET, RUNS_BUCKET, SESSION) is False
    monkeypatch.setenv("TESSERA_SINGLE_TENANT", "true")
    assert auth.can_access_run(user, s3, ECO_BUCKET, RUNS_BUCKET, SESSION) is True
    # still bound to the ecosystem in the URL, and still needs a parseable session id
    assert auth.can_access_run(user, s3, ECO_BUCKET, RUNS_BUCKET, SESSION, expected_eco_id="mallory-eco") is False
    assert auth.can_access_run(user, s3, ECO_BUCKET, RUNS_BUCKET, "not-a-session") is False


def test_run_authz_fails_closed_on_s3_error(s3, monkeypatch):
    mod = _load("run-artifact", monkeypatch)
    monkeypatch.setattr(mod, "can_access_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("s3 down")))
    assert _artifact(mod, MALLORY)["statusCode"] == 500
    gate = _load("gate-decision", monkeypatch)
    monkeypatch.setattr(gate, "can_access_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("s3 down")))
    assert _gate(gate, MALLORY, body={"task_token": "t", "decision": "stop"})["statusCode"] == 500


def test_gate_decision_scopes_payload_key_and_requires_matching_gate_record(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    sent = []
    monkeypatch.setattr(mod.sfn, "send_task_success", lambda **k: sent.append(k))
    monkeypatch.setattr(mod.sfn, "send_task_failure", lambda **k: sent.append(k))
    s3.put_object(Bucket=RUNS_BUCKET, Key="runs/mallory-eco-0a1b2c3d/secret.json", Body=b'{"leak": true}')
    base = {"task_token": "tok", "decision": "continue", "agent_id": "a1", "gate_type": "citation"}
    # alice owns SESSION but points payload_key at another run
    r = _gate(mod, ALICE, body={**base, "payload_key": "runs/mallory-eco-0a1b2c3d/secret.json"})
    assert r["statusCode"] == 400 and sent == []
    assert _gate(mod, ALICE, body={**base, "payload_key": f"runs/{SESSION}/../x.json"})["statusCode"] == 400
    assert _gate(mod, ALICE, body={**base, "agent_id": "../mallory-eco-0a1b2c3d/a1"})["statusCode"] == 400
    assert _gate(mod, ALICE, body={k: v for k, v in base.items() if k != "agent_id"})["statusCode"] == 400
    # no gate record for this run/agent: a foreign token is never sent to Step Functions
    r = _gate(mod, ALICE, body=base)
    assert r["statusCode"] == 200 and json.loads(r["body"]).get("already_resolved") is True and sent == []
    # a record issued with a different token cannot be resolved with this one
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/a1/gate_decision.json", Body=b'{"task_token": "real-token"}')
    assert _gate(mod, ALICE, body=base)["statusCode"] == 403 and sent == []
    # record without a token never matches
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/a1/gate_decision.json", Body=b'{}')
    assert _gate(mod, ALICE, body=base)["statusCode"] == 403 and sent == []
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/a1/gate_decision.json", Body=b'{"task_token": "real-token"}')
    ok = _gate(mod, ALICE, body={**base, "task_token": "real-token", "payload_key": f"runs/{SESSION}/a1/gate_payload.json"})
    assert ok["statusCode"] == 200 and len(sent) == 1


def test_gate_decision_reads_sanitized_gate_record_and_fails_closed(s3, monkeypatch):
    mod = _load("gate-decision", monkeypatch)
    sent = []
    monkeypatch.setattr(mod.sfn, "send_task_success", lambda **k: sent.append(k))
    monkeypatch.setattr(mod.sfn, "send_task_failure", lambda **k: sent.append(k))
    # agent-invoker writes the record with sanitized ids ("a.b" -> "a-b")
    s3.put_object(Bucket=RUNS_BUCKET, Key=f"runs/{SESSION}/a-b/gate_decision.json", Body=b'{"task_token": "t1"}')
    body = {"task_token": "t1", "decision": "stop", "agent_id": "a.b", "gate_type": "citation"}
    assert _gate(mod, ALICE, body=body)["statusCode"] == 200 and len(sent) == 1
    assert _gate(mod, ALICE, body={**body, "task_token": "other"})["statusCode"] == 403
    monkeypatch.setattr(mod.s3, "get_object", lambda **k: (_ for _ in ()).throw(RuntimeError("s3 down")))
    assert _gate(mod, ALICE, body=body)["statusCode"] == 500


def test_presign_upload_run_keys_stay_in_one_segment(s3, monkeypatch):
    monkeypatch.setenv("RUNS_BUCKET", RUNS_BUCKET)
    mod = _load("presign-upload", monkeypatch)
    up = lambda **b: mod.handler(_ev(MALLORY, body={"filename": "f.txt", "type": "run", **b}, method="POST"), None)  # noqa: E731
    assert up(sessionId="runs/alice-private-0a1b2c3d")["statusCode"] == 400
    assert up(sessionId="a/b")["statusCode"] == 400
    assert up(sessionId="guidance")["statusCode"] == 400
    assert up(sessionId="draft-123", filename="../x.txt")["statusCode"] == 400
    ok = up(sessionId="draft-123")
    assert ok["statusCode"] == 200 and json.loads(ok["body"])["key"] == "draft-123/inputs/f.txt"


def test_domains_assign_does_not_write_domain_for_non_owner(domains, s3):
    s3.put_object(Bucket=ECO_BUCKET, Key="ecosystems/mallory-eco.yaml",
                  Body=b"owner: mallory\necosystem:\n  name: M\nagents: []\n")
    before = s3.get_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml")["Body"].read()
    r = domains.handler(_dom_ev(MALLORY, "assign", "acme", {"ecosystem_id": "mallory-eco"}), None)
    assert r["statusCode"] == 200  # plan is returned for the caller's own ecosystem
    assert s3.get_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml")["Body"].read() == before
    r = domains.handler(_dom_ev(ALICE, "assign", "acme", {"ecosystem_id": "alice-private"}), None)
    assert b"alice-private" in s3.get_object(Bucket=ECO_BUCKET, Key="domains/acme.yaml")["Body"].read()


def test_ws_sfn_complete_is_internal_only(s3, monkeypatch):
    mod = _ws_mod(monkeypatch)
    pushed = []
    monkeypatch.setattr(mod, "push_to_session", lambda sid, data: pushed.append((sid, data)))
    client = _ws_ev("mallory", {"session_id": SESSION, "status": "FAILED"})
    assert mod.on_sfn_complete(client)["statusCode"] == 403 and pushed == []
    assert mod.on_sfn_complete({"session_id": SESSION, "status": "SUCCEEDED"})["statusCode"] == 200
    assert pushed and pushed[0][1]["type"] == "RUN_FINISHED"
