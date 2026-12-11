#!/usr/bin/env python3
"""What runs where: the version deployed in each environment of each app.

    scripts/versions.py record --app koklo --env staging --repository koklo-dev/koklo \\
        --ref <sha> --image-tag <tag> --version <tag or vX.Y.Z> --run-url <url>
    scripts/versions.py publish [--summary FILE] [--no-issue]
    scripts/versions.py show

record   writes deployments/<app>/<env>.json in the state bucket: the current
         deployment and the 20 before it. deploy-app.yml calls it after each
         successful apply.
publish  renders every app and environment as one table, into the job summary
         and the body of the issue « Versions déployées » of this repo (label
         `versions`, created on first use). Needs GH_TOKEN with issues:write.
show     prints the table.

Environment: TF_STATE_BUCKET, AWS_ENDPOINT_URL_S3, AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY (the R2 state backend, as for deploy-app.sh).
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

PREFIX = "deployments/"
HISTORY = 20
ISSUE_TITLE = "Versions déployées"
ISSUE_LABEL = "versions"
ENV_ORDER = {"production": 0, "staging": 1}
RELEASE = re.compile(r"v?\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?")


def aws(*args, stdin=None):
    out = subprocess.run(["aws", *args], input=stdin, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"aws {' '.join(args[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout


def bucket():
    name = os.environ.get("TF_STATE_BUCKET")
    if not name:
        sys.exit("TF_STATE_BUCKET is required")
    return name


def read(key):
    try:
        return json.loads(aws("s3", "cp", f"s3://{bucket()}/{key}", "-"))
    except RuntimeError as e:
        if "404" in str(e) or "Not Found" in str(e) or "NoSuchKey" in str(e):
            return None
        raise


def record(a):
    key = f"{PREFIX}{a.app}/{a.env}.json"
    doc = read(key) or {"app": a.app, "environment": a.env, "current": None, "history": []}
    entry = {
        "version": a.version or a.image_tag,
        "image_tag": a.image_tag,
        "repository": a.repository,
        "ref": a.ref,
        "run_url": a.run_url,
        "deployed_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if doc.get("current"):
        doc["history"] = ([doc["current"]] + doc.get("history", []))[:HISTORY]
    doc["current"] = entry
    aws("s3", "cp", "-", f"s3://{bucket()}/{key}", "--content-type", "application/json",
        stdin=json.dumps(doc, indent=2) + "\n")
    print(f"recorded {a.app}/{a.env} = {entry['version']}")


def load_all():
    listing = aws("s3", "ls", f"s3://{bucket()}/{PREFIX}", "--recursive")
    docs = []
    for line in listing.splitlines():
        key = line.split()[-1] if line.strip() else ""
        if key.endswith(".json"):
            doc = read(key)
            if doc and doc.get("current"):
                docs.append(doc)
    return sorted(docs, key=lambda d: (d["app"], ENV_ORDER.get(d["environment"], 9), d["environment"]))


def version_cell(e):
    repo, v = e["repository"], e["version"]
    if RELEASE.fullmatch(v):
        return f"[**{v}**](https://github.com/{repo}/releases/tag/{v})"
    return f"`{v}`"


def render(docs):
    if not docs:
        return "Aucun déploiement enregistré pour l'instant.\n"
    lines = [
        "| App | Environnement | Version | Commit | Déployé le (UTC) | Run |",
        "|---|---|---|---|---|---|",
    ]
    for d in docs:
        e = d["current"]
        commit = f"[`{e['ref'][:7]}`](https://github.com/{e['repository']}/commit/{e['ref']})"
        when = e["deployed_at"].replace("T", " ").rstrip("Z")
        lines.append(f"| [{d['app']}](https://github.com/{e['repository']}) | {d['environment']} | "
                     f"{version_cell(e)} | {commit} | {when} | [run]({e['run_url']}) |")
    lines += ["", "<details><summary>Déploiements précédents</summary>", ""]
    for d in docs:
        past = d.get("history", [])[:5]
        if past:
            lines.append(f"**{d['app']} / {d['environment']}** : " + " · ".join(
                f"{version_cell(e)} ({e['deployed_at'][:10]})" for e in past))
            lines.append("")
    lines += ["</details>", "",
              "_Mis à jour à chaque déploiement par `scripts/versions.py` (workflow Deploy app). "
              "Version en gras : une release ; sinon le tag d'image (SHA court)._", ""]
    return "\n".join(lines)


def gh(*args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout.strip()


def publish(a):
    body = f"# {ISSUE_TITLE}\n\n" + render(load_all())
    if a.summary:
        with open(a.summary, "a") as f:
            f.write(body)
    if a.no_issue:
        return
    subprocess.run(["gh", "label", "create", ISSUE_LABEL, "--color", "0E8A16",
                    "--description", "Versions deployed by infra"], capture_output=True)
    n = gh("issue", "list", "--label", ISSUE_LABEL, "--state", "open", "--json", "number",
           "--jq", ".[0].number // empty")
    if n:
        gh("issue", "edit", n, "--body", body)
    else:
        n = gh("issue", "create", "--title", ISSUE_TITLE, "--label", ISSUE_LABEL, "--body", body)
    print(f"issue {n} updated")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    for name in ("app", "env", "repository", "ref", "image-tag", "run-url"):
        r.add_argument(f"--{name}", required=True)
    r.add_argument("--version", default="")
    pub = sub.add_parser("publish")
    pub.add_argument("--summary")
    pub.add_argument("--no-issue", action="store_true")
    sub.add_parser("show")
    a = p.parse_args()
    if a.cmd == "record":
        record(a)
    elif a.cmd == "publish":
        publish(a)
    else:
        print(render(load_all()))


if __name__ == "__main__":
    main()
