#!/usr/bin/env python3
"""Back-fill the `owner` field on ecosystems that have none.

Ecosystems without `owner` are admin-only since the ecosystem-authorization fix, so any
ecosystem that lost its owner (the builder UI used to drop it on re-save) must be repaired.

Owner is inferred, in priority order, from:
  1. The Verified Permissions owner policy created when the ecosystem was first saved
     (`permit(principal == Tessera::User::"<sub>", action, resource == Tessera::Ecosystem::"<id>")`).
  2. The newest `ecosystems/_versions/<id>-v<N>.yaml` snapshot that still carries an owner.
  3. An operator-supplied CSV (`--owners-file`, columns: ecosystem_id,owner_sub) — also overrides 1 and 2.

If sources 1 and 2 disagree, the ecosystem is reported as CONFLICT and left alone unless
the CSV resolves it. Platform ecosystems are skipped (they are intentionally ownerless).

Dry-run by default. `--apply` writes. Each changed object is first saved to --backup-dir, and
the edit is a one-line insert of `owner: <sub>` so comments and formatting are untouched.

  python3 scripts/backfill-ecosystem-owners.py --bucket B --policy-store-id P            # dry run
  python3 scripts/backfill-ecosystem-owners.py --bucket B --policy-store-id P --apply
"""
import argparse
import csv
import os
import re
import sys
import time

import yaml

SUB_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")  # Cognito sub (UUID); strict: it is written into YAML
OWNER_DESC_RE = re.compile(r"^Owner policy: user=(\S+) full access on (\S+)$")
OWNER_STMT_RE = re.compile(
    r'^permit\(principal == Tessera::User::"([^"]+)", action, resource == Tessera::Ecosystem::"([^"]+)"\);$')
VERSION_RE = re.compile(r"^ecosystems/_versions/(.+)-v(\d+)\.yaml$")


def _paginate_keys(s3, bucket, prefix):
    token = None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        r = s3.list_objects_v2(**kw)
        for o in r.get("Contents", []):
            yield o["Key"]
        if not r.get("IsTruncated"):
            return
        token = r.get("NextContinuationToken")


def avp_owners(avp, policy_store_id):
    """{eco_id: set(sub)} from AVP owner policies. Description pre-filters; the statement confirms."""
    owners = {}
    token = None
    while True:
        kw = {"policyStoreId": policy_store_id, "filter": {"policyType": "STATIC"}}
        if token:
            kw["nextToken"] = token
        r = avp.list_policies(**kw)
        for p in r.get("policies", []):
            desc = ((p.get("definition") or {}).get("static") or {}).get("description", "")
            if not OWNER_DESC_RE.match(desc):
                continue
            stmt = avp.get_policy(policyStoreId=policy_store_id, policyId=p["policyId"])[
                "definition"]["static"]["statement"]
            m = OWNER_STMT_RE.match(stmt.strip())
            if m:
                owners.setdefault(m.group(2), set()).add(m.group(1))
        token = r.get("nextToken")
        if not token:
            return owners


def snapshot_owners(s3, bucket):
    """{eco_id: owner} from the newest snapshot of each ecosystem that still has an owner."""
    newest = {}  # eco_id -> (version, key)
    for key in _paginate_keys(s3, bucket, "ecosystems/_versions/"):
        m = VERSION_RE.match(key)
        if not m:
            continue
        eco, ver = m.group(1), int(m.group(2))
        # Walk newest-first below; just collect all.
        newest.setdefault(eco, []).append((ver, key))
    result = {}
    for eco, items in newest.items():
        for _, key in sorted(items, reverse=True):
            try:
                cfg = yaml.safe_load(s3.get_object(Bucket=bucket, Key=key)["Body"].read()) or {}
            except Exception:
                continue
            if isinstance(cfg, dict) and cfg.get("owner"):
                result[eco] = str(cfg["owner"])
                break
    return result


def load_overrides(path):
    out = {}
    if not path:
        return out
    with open(path, newline="") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0].strip() and not row[0].startswith("#") and row[0] != "ecosystem_id":
                out[row[0].strip()] = row[1].strip()
    return out


def add_owner(text, owner):
    """Insert a top-level `owner:` line, after a leading `---` marker if present."""
    line = f"owner: {owner}\n"
    lines = text.splitlines(keepends=True)
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s == "---":
            return "".join(lines[:i + 1]) + line + "".join(lines[i + 1:])
        break
    return line + text


def plan(s3, avp, bucket, policy_store_id, overrides):
    """Return list of dicts: {eco, status, owner, source, detail}."""
    avp_map = avp_owners(avp, policy_store_id) if avp is not None else {}
    snap_map = snapshot_owners(s3, bucket)
    rows = []
    for key in _paginate_keys(s3, bucket, "ecosystems/"):
        rel = key[len("ecosystems/"):]
        if "/" in rel or not rel.endswith(".yaml"):
            continue  # skips _versions/, _platform/, <id>/files/...
        eco = rel[:-len(".yaml")]
        text = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
        try:
            cfg = yaml.safe_load(text)
        except yaml.YAMLError:
            rows.append({"eco": eco, "status": "SKIP", "owner": "", "source": "", "detail": "unparseable YAML"})
            continue
        if not isinstance(cfg, dict):
            continue
        eco_block = cfg.get("ecosystem") if isinstance(cfg.get("ecosystem"), dict) else {}
        if cfg.get("owner") or cfg.get("platform") or eco_block.get("platform"):
            continue  # already owned, or platform (intentionally ownerless)

        cands = {}
        if eco in overrides:
            cands["csv"] = {overrides[eco]}
        else:
            if avp_map.get(eco):
                cands["avp"] = avp_map[eco]
            if snap_map.get(eco):
                cands["snapshot"] = {snap_map[eco]}
        all_owners = set().union(*cands.values()) if cands else set()
        if not all_owners:
            rows.append({"eco": eco, "status": "UNRESOLVED", "owner": "", "source": "",
                         "detail": "no owner policy or snapshot; supply via --owners-file"})
        elif len(all_owners) > 1:
            rows.append({"eco": eco, "status": "CONFLICT", "owner": "", "source": ",".join(cands),
                         "detail": f"candidates: {sorted(all_owners)}"})
        else:
            owner = next(iter(all_owners))
            if not SUB_RE.match(owner):
                rows.append({"eco": eco, "status": "SKIP", "owner": "", "source": ",".join(cands),
                             "detail": f"owner value {owner!r} is not a valid sub"})
            else:
                rows.append({"eco": eco, "status": "FIX", "owner": owner, "source": ",".join(cands), "detail": ""})
    return rows


def apply_fixes(s3, bucket, rows, backup_dir):
    done = 0
    os.makedirs(backup_dir, exist_ok=True)
    for r in rows:
        if r["status"] != "FIX":
            continue
        key = f"ecosystems/{r['eco']}.yaml"
        obj = s3.get_object(Bucket=bucket, Key=key)
        text = obj["Body"].read().decode("utf-8")
        before = yaml.safe_load(text)
        if before.get("owner"):  # changed since planning
            r["status"], r["detail"] = "SKIP", "owner appeared since planning"
            continue
        new_text = add_owner(text, r["owner"])
        after = yaml.safe_load(new_text)
        expected = dict(before, owner=r["owner"])
        if after != expected:
            r["status"], r["detail"] = "SKIP", "verification of edited YAML failed; not written"
            continue
        with open(os.path.join(backup_dir, f"{r['eco']}.yaml"), "w") as f:
            f.write(text)
        s3.put_object(Bucket=bucket, Key=key, Body=new_text.encode("utf-8"),
                      ContentType=obj.get("ContentType") or "text/yaml")
        r["status"] = "FIXED"
        done += 1
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True, help="ecosystems bucket name")
    ap.add_argument("--policy-store-id", default="", help="Verified Permissions policy store id (omit to skip source 1)")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--owners-file", default="", help="CSV ecosystem_id,owner_sub (overrides inference)")
    ap.add_argument("--backup-dir", default=f"owner-backfill-backup-{time.strftime('%Y%m%d-%H%M%S')}")
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = ap.parse_args(argv)

    import boto3
    s3 = boto3.client("s3", region_name=args.region)
    avp = boto3.client("verifiedpermissions", region_name=args.region) if args.policy_store_id else None
    rows = plan(s3, avp, args.bucket, args.policy_store_id, load_overrides(args.owners_file))

    if args.apply:
        apply_fixes(s3, args.bucket, rows, args.backup_dir)

    for r in sorted(rows, key=lambda x: (x["status"], x["eco"])):
        print(f"{r['status']:<11} {r['eco']:<50} {r['owner']:<38} {r['source']:<14} {r['detail']}")
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("\n" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) + ("" if args.apply else "  (dry run; use --apply)"))
    if args.apply and any(r["status"] == "FIXED" for r in rows):
        print(f"Originals backed up to {args.backup_dir}/")
    return 1 if any(r["status"] in ("UNRESOLVED", "CONFLICT") for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
