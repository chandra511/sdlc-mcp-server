"""A stand-in for the ``aws``, ``az``, ``gcloud`` and ``docker`` CLIs, for the cloud provider tests.

``install(folder)`` writes wrapper executables (``.cmd`` on Windows, shell scripts elsewhere) that run this
file with the CLI's name and a JSON state file. Every call is appended to ``state["calls"]``; cloud resources
(repositories, task definitions, services, container apps, revisions, jobs, secrets, objects) live in the
state, so a later ``describe`` sees what an earlier ``create`` made. Answers are shaped like the real CLIs'
JSON (only the fields the providers read, plus a few more).

Behaviour switches in the state: ``logged_out`` (every call fails like an expired login), ``fail``
(``{"<words prefix>": "error text"}``). Image versions decide health: tag ``9.9.9`` never becomes healthy,
tag ``8.8.8`` fails its migration.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

BROKEN, BAD_MIGRATION = "9.9.9", "8.8.8"
DUMP = b"PGDMP fake dump"


def install(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "state.json"
    state.write_text(json.dumps({"calls": [], "fail": {}}), encoding="utf-8")
    for cli in ("aws", "az", "gcloud", "docker"):
        if sys.platform == "win32":
            (folder / f"{cli}.cmd").write_text(
                f'@"{sys.executable}" "{__file__}" {cli} "{state}" %*\r\n', encoding="utf-8"
            )
        else:
            path = folder / cli
            path.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{__file__}" {cli} "{state}" "$@"\n', encoding="utf-8"
            )
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return state


def load(state: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(state.read_text(encoding="utf-8"))
    return data


def save(state: Path, data: dict[str, Any]) -> None:
    state.write_text(json.dumps(data), encoding="utf-8")


class Fail(Exception):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def opt(args: list[str], name: str, default: str | None = None) -> str | None:
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


def opts(args: list[str], name: str) -> list[str]:
    """All values after ``name`` up to the next flag (``--services a b``)."""
    if name not in args:
        return []
    out = []
    for a in args[args.index(name) + 1 :]:
        if a.startswith("--"):
            break
        out.append(a)
    return out


def words(args: list[str]) -> list[str]:
    out, skip = [], False
    for a in args:
        if skip and (a == "-" or not a.startswith("-")):
            skip = False
            continue
        skip = False
        if a.startswith("-"):
            skip = "=" not in a and a not in ("--force", "--wait", "--quiet", "--yes", "--overwrite")
            continue
        out.append(a)
    return out


def read_file(ref: str) -> str:
    return Path(ref.removeprefix("file://")).read_text(encoding="utf-8")


def tag(image: str) -> str:
    return image.rsplit(":", 1)[-1]


# ---- aws ---------------------------------------------------------------------------------------------------


def aws(st: dict[str, Any], args: list[str]) -> Any:
    a = st.setdefault(
        "aws",
        {"repos": [], "secrets": {}, "tds": {}, "services": {}, "tasks": {}, "s3": {}, "log_groups": []},
    )
    w = words(args)
    cmd = " ".join(w[:2])
    if cmd == "sts get-caller-identity":
        return {"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/dev/me"}
    if cmd == "ecs describe-clusters":
        return {
            "clusters": [
                {"clusterName": c, "status": "ACTIVE"} for c in opts(args, "--clusters") if c == "app"
            ]
        }
    if cmd == "ecr describe-repositories":
        name = opts(args, "--repository-names")[0]
        if name not in a["repos"]:
            raise Fail(f"An error occurred (RepositoryNotFoundException): repository {name} not found", 254)
        return {"repositories": [{"repositoryName": name}]}
    if cmd == "ecr create-repository":
        a["repos"].append(opt(args, "--repository-name"))
        return {"repository": {"repositoryName": opt(args, "--repository-name")}}
    if cmd == "ecr get-login-password":
        return "fake-ecr-login-token-0123456789"
    if cmd == "secretsmanager describe-secret":
        sid = str(opt(args, "--secret-id"))
        if sid not in a["secrets"]:
            raise Fail("An error occurred (ResourceNotFoundException): Secrets Manager can't find it", 254)
        return {"ARN": f"arn:aws:secretsmanager:eu-west-1:123456789012:secret:{sid}-AbCd", "Name": sid}
    if cmd in ("secretsmanager create-secret", "secretsmanager put-secret-value"):
        sid = str(opt(args, "--name") or opt(args, "--secret-id"))
        a["secrets"][sid] = json.loads(read_file(str(opt(args, "--secret-string"))))
        return {"ARN": f"arn:aws:secretsmanager:eu-west-1:123456789012:secret:{sid}-AbCd", "Name": sid}
    if cmd == "logs create-log-group":
        group = opt(args, "--log-group-name")
        if group in a["log_groups"]:
            raise Fail("An error occurred (ResourceAlreadyExistsException): exists", 254)
        a["log_groups"].append(group)
        return None
    if cmd == "ecs register-task-definition":
        doc = json.loads(read_file(str(opt(args, "--cli-input-json"))))
        rev = sum(1 for k in a["tds"] if k.split(":")[-2].endswith(doc["family"])) + 1
        arn = f"arn:aws:ecs:eu-west-1:123456789012:task-definition/{doc['family']}:{rev}"
        a["tds"][arn] = doc
        return {"taskDefinition": {**doc, "taskDefinitionArn": arn, "revision": rev}}
    if cmd == "ecs run-task":
        td = a["tds"][str(opt(args, "--task-definition"))]
        overrides = json.loads(read_file(str(opt(args, "--overrides"))))
        json.loads(read_file(str(opt(args, "--network-configuration"))))
        ov = (overrides.get("containerOverrides") or [{}])[0]
        container = td["containerDefinitions"][0]
        code = 0
        if ov.get("command") and tag(container["image"]) == BAD_MIGRATION:
            code = 1
        env = {e["name"]: e["value"] for e in ov.get("environment", [])}
        if env.get("SDLC_OP") == "backup":
            a["s3"][env["SDLC_KEY"]] = DUMP.decode()
        elif env.get("SDLC_OP") == "restore" and env["SDLC_KEY"] not in a["s3"]:
            code = 1
        arn = f"arn:aws:ecs:eu-west-1:123456789012:task/app/{len(a['tasks']) + 1:032x}"
        a["tasks"][arn] = {"exitCode": code, "name": container["name"]}
        return {"tasks": [{"taskArn": arn, "lastStatus": "PROVISIONING"}], "failures": []}
    if cmd == "ecs wait":
        if w[2] == "services-stable":
            for name in opts(args, "--services"):
                if a["services"].get(name, {}).get("rollout") == "FAILED":
                    raise Fail("Waiter ServicesStable failed: Max attempts exceeded", 255)
        return None
    if cmd == "ecs describe-tasks":
        arn = opts(args, "--tasks")[0]
        t = a["tasks"][arn]
        return {
            "tasks": [
                {
                    "taskArn": arn,
                    "lastStatus": "STOPPED",
                    "stoppedReason": "Essential container exited",
                    "containers": [{"name": t["name"], "exitCode": t["exitCode"]}],
                }
            ]
        }
    if cmd == "ecs describe-services":
        found, failures = [], []
        for name in opts(args, "--services"):
            svc = a["services"].get(name)
            if svc is None:
                failures.append({"arn": name, "reason": "MISSING"})
                continue
            ok = svc["rollout"] == "COMPLETED"
            found.append(
                {
                    "serviceName": name,
                    "status": svc["status"],
                    "desiredCount": svc["desired"],
                    "runningCount": svc["desired"] if ok else 0,
                    "taskDefinition": svc["td"],
                    "deployments": [
                        {
                            "rolloutState": svc["rollout"],
                            "rolloutStateReason": "circuit breaker"
                            if not ok
                            else "ECS deployment completed.",
                        }
                    ],
                }
            )
        return {"services": found, "failures": failures}
    if cmd in ("ecs create-service", "ecs update-service"):
        if w[1] == "create-service":
            spec = json.loads(read_file(str(opt(args, "--cli-input-json"))))
            name, td, desired = spec["serviceName"], spec["taskDefinition"], spec["desiredCount"]
            a["services"][name] = {"status": "ACTIVE", "spec": spec}
        else:
            name = str(opt(args, "--service"))
            svc = a["services"][name]
            td, desired = opt(args, "--task-definition") or svc["td"], int(str(opt(args, "--desired-count")))
        image = a["tds"][td]["containerDefinitions"][0]["image"]
        a["services"][name].update(
            td=td, desired=desired, rollout="FAILED" if tag(image) == BROKEN else "COMPLETED"
        )
        return {"service": {"serviceName": name}}
    if cmd == "ecs delete-service":
        a["services"].pop(str(opt(args, "--service")), None)
        return {"service": {}}
    if cmd == "logs tail":
        prefix = opt(args, "--log-stream-name-prefix")
        return f"2026-12-05T10:00:00 {prefix}/{prefix}/abc INFO started\n"
    if cmd == "s3 cp":
        src, dest = w[2], w[3]
        if src.startswith("s3://"):
            key = src.split("/", 3)[3]
            if key not in a["s3"]:
                raise Fail("fatal error: An error occurred (404) when calling the HeadObject operation", 1)
            Path(dest).write_bytes(a["s3"][key].encode())
        else:
            a["s3"][dest.split("/", 3)[3]] = Path(src).read_bytes().decode()
        return None
    if cmd == "s3 rm":
        a["s3"].pop(w[2].split("/", 3)[3], None)
        return None
    raise Fail(f"fakecloud: unsupported aws call {w}", 2)


# ---- az ----------------------------------------------------------------------------------------------------


def _yaml(path: str) -> dict[str, Any]:
    import yaml

    doc: dict[str, Any] = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return doc


def az(st: dict[str, Any], args: list[str]) -> Any:
    z = st.setdefault("az", {"apps": {}, "jobs": {}, "executions": {}, "blobs": {}})
    w = words(args)
    key = " ".join(w[:3])
    name = opt(args, "--name")
    if w[:2] == ["account", "show"]:
        return {"id": "00000000-0000-0000-0000-000000000001", "user": {"name": "dev@example.test"}}
    if w[:2] == ["identity", "show"]:
        return {"clientId": "11111111-2222-3333-4444-555555555555"}
    if w[:2] == ["acr", "login"]:
        return None
    if key == "containerapp env show":
        return {
            "id": "/subscriptions/x/resourceGroups/rg/providers/Microsoft.App/managedEnvironments/"
            + str(name),
            "location": "westeurope",
            "properties": {"defaultDomain": "calm-sea-1.westeurope.azurecontainerapps.io"},
        }
    if w[:2] == ["containerapp", "show"]:
        app = z["apps"].get(name)
        if app is None:
            raise Fail(
                f"(ResourceNotFound) The Resource 'Microsoft.App/containerApps/{name}' was not found.", 3
            )
        return {"name": name, "properties": {"configuration": {"ingress": {"fqdn": f"{name}.calm-sea-1.io"}}}}
    if w[:2] == ["containerapp", "create"] or w[:2] == ["containerapp", "update"]:
        spec = _yaml(str(opt(args, "--yaml")))
        tmpl = spec["properties"]["template"]
        image = tmpl["containers"][0]["image"]
        rev = f"{name}--{tmpl['revisionSuffix']}"
        app = z["apps"].setdefault(name, {"revisions": {}, "spec": None})
        app["spec"] = spec
        healthy = tag(image) != BROKEN
        app["revisions"][rev] = {
            "provisioningState": "Provisioned" if healthy else "Failed",
            "healthState": "Healthy" if healthy else "Unhealthy",
            "runningState": "Running" if healthy else "Failed",
            "active": True,
            "trafficWeight": 0,
            "replicas": 1,
            "template": {"containers": [{"image": image}]},
        }
        return {"name": name}
    if key == "containerapp revision show":
        rev = z["apps"].get(name, {}).get("revisions", {}).get(opt(args, "--revision"))
        if rev is None:
            raise Fail("(ContainerAppRevisionNotFound) revision not found", 3)
        return {"name": opt(args, "--revision"), "properties": rev}
    if key == "containerapp revision list":
        return [{"name": r, "properties": p} for r, p in z["apps"].get(name, {}).get("revisions", {}).items()]
    if key in ("containerapp revision activate", "containerapp revision deactivate"):
        z["apps"][name]["revisions"][opt(args, "--revision")]["active"] = w[2] == "activate"
        return None
    if key == "containerapp ingress traffic":
        target, _, weight = str(opt(args, "--revision-weight")).partition("=")
        for r, p in z["apps"][name]["revisions"].items():
            p["trafficWeight"] = int(weight) if r == target else 0
        return [{"revisionName": target, "weight": int(weight)}]
    if key == "containerapp job show":
        if name not in z["jobs"]:
            raise Fail("(ResourceNotFound) job not found", 3)
        return {"name": name}
    if key in ("containerapp job create", "containerapp job update"):
        z["jobs"][name] = _yaml(str(opt(args, "--yaml")))
        return {"name": name}
    if key == "containerapp job start":
        container = z["jobs"][name]["properties"]["template"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        ok = tag(container["image"]) != BAD_MIGRATION
        blob = f"{env.get('SDLC_ACCOUNT')}/{env.get('SDLC_CONTAINER')}/{env.get('SDLC_KEY')}"
        if env.get("SDLC_OP") == "backup":
            z["blobs"][blob] = DUMP.decode()
        elif env.get("SDLC_OP") == "restore":
            ok = blob in z["blobs"]
        execution = f"{name}-{len(z['executions']) + 1}"
        z["executions"][execution] = "Succeeded" if ok else "Failed"
        return {"id": f"/subscriptions/x/jobs/{name}/executions/{execution}", "name": execution}
    if w[:4] == ["containerapp", "job", "execution", "show"]:
        return {"properties": {"status": z["executions"][opt(args, "--job-execution-name")]}}
    if key == "containerapp logs show":
        return f'{{"Log": "{name} started"}}\n'
    if w[:2] == ["containerapp", "delete"]:
        z["apps"].pop(name, None)
        return None
    if w[:2] == ["storage", "blob"]:
        blob = f"{opt(args, '--account-name')}/{opt(args, '--container-name')}/{name}"
        if w[2] == "download":
            if blob not in z["blobs"]:
                raise Fail("ErrorCode:BlobNotFound", 1)
            Path(str(opt(args, "--file"))).write_bytes(z["blobs"][blob].encode())
        elif w[2] == "upload":
            z["blobs"][blob] = Path(str(opt(args, "--file"))).read_bytes().decode()
        else:
            z["blobs"].pop(blob, None)
        return None
    raise Fail(f"fakecloud: unsupported az call {w}", 2)


# ---- gcloud ------------------------------------------------------------------------------------------------


def gcloud(st: dict[str, Any], args: list[str]) -> Any:
    g = st.setdefault(
        "gcloud",
        {
            "repos": [],
            "secrets": {},
            "jobs": {},
            "services": {},
            "revisions": {},
            "objects": {},
            "executions": 0,
        },
    )
    w = words(args)
    if w[:2] == ["projects", "describe"]:
        return {"projectId": w[2], "projectNumber": "123456789"}
    if w[:3] == ["artifacts", "repositories", "describe"]:
        if w[3] not in g["repos"]:
            raise Fail(
                f"ERROR: (gcloud.artifacts.repositories.describe) NOT_FOUND: Repository {w[3]} not found", 1
            )
        return {"name": w[3]}
    if w[:3] == ["artifacts", "repositories", "create"]:
        g["repos"].append(w[3])
        return {"name": w[3]}
    if w[:2] == ["auth", "configure-docker"]:
        return None
    if w[:2] == ["secrets", "describe"]:
        if w[2] not in g["secrets"]:
            raise Fail(f"ERROR: (gcloud.secrets.describe) NOT_FOUND: Secret [{w[2]}] not found", 1)
        return {"name": w[2], "labels": g["secrets"][w[2]]["labels"]}
    if w[:2] == ["secrets", "create"]:
        labels = dict(x.split("=", 1) for x in str(opt(args, "--labels")).split(","))
        g["secrets"][w[2]] = {"labels": labels, "versions": [sys.stdin.read()]}
        return None
    if w[:3] == ["secrets", "versions", "add"]:
        g["secrets"][w[3]]["versions"].append(sys.stdin.read())
        return None
    if w[:2] == ["secrets", "update"]:
        k, _, v = str(opt(args, "--update-labels")).partition("=")
        g["secrets"][w[2]]["labels"][k] = v
        return None
    if w[:3] == ["run", "jobs", "replace"]:
        spec = _yaml(w[3])
        g["jobs"][spec["metadata"]["name"]] = spec
        return spec
    if w[:3] == ["run", "jobs", "execute"]:
        spec = g["jobs"][w[3]]
        container = spec["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        env.update(dict(x.split("=", 1) for x in str(opt(args, "--update-env-vars", "")).split(",") if x))
        ok = tag(container["image"]) != BAD_MIGRATION
        obj = f"{env.get('SDLC_BUCKET')}/{env.get('SDLC_KEY')}"
        if env.get("SDLC_OP") == "backup":
            g["objects"][obj] = DUMP.decode()
        elif env.get("SDLC_OP") == "restore":
            ok = obj in g["objects"]
        g["executions"] += 1
        if not ok:
            raise Fail(f"ERROR: (gcloud.run.jobs.execute) The execution failed. {w[3]}-x{g['executions']}", 1)
        return {"metadata": {"name": f"{w[3]}-x{g['executions']}"}}
    if w[:3] == ["run", "services", "replace"]:
        spec = _yaml(w[3])
        name, tmpl = spec["metadata"]["name"], spec["spec"]["template"]
        ready = tag(tmpl["spec"]["containers"][0]["image"]) != BROKEN
        g["revisions"][tmpl["metadata"]["name"]] = ready
        svc = g["services"].setdefault(name, {"traffic": {}, "spec": None})
        svc["spec"], svc["latest"] = spec, tmpl["metadata"]["name"]
        if not ready:
            raise Fail(
                f"ERROR: (gcloud.run.services.replace) Revision '{tmpl['metadata']['name']}' is not ready "
                "and cannot serve traffic. The user-provided container failed to start.",
                1,
            )
        svc["traffic"] = {t["revisionName"]: t["percent"] for t in spec["spec"]["traffic"]}
        return spec
    if w[:3] == ["run", "services", "describe"]:
        svc = g["services"].get(w[3])
        if svc is None:
            raise Fail(f"ERROR: (gcloud.run.services.describe) Cannot find service [{w[3]}]", 1)
        return {
            "metadata": {"name": w[3]},
            "status": {
                "url": f"https://{w[3]}-abc123-ew.a.run.app",
                "conditions": [{"type": "Ready", "status": "True"}],
                "traffic": [{"revisionName": r, "percent": p} for r, p in svc["traffic"].items()],
                "latestCreatedRevisionName": svc["latest"],
            },
        }
    if w[:3] == ["run", "revisions", "describe"]:
        if w[3] not in g["revisions"]:
            raise Fail(f"ERROR: (gcloud.run.revisions.describe) Cannot find revision [{w[3]}]", 1)
        return {
            "status": {
                "conditions": [{"type": "Ready", "status": "True" if g["revisions"][w[3]] else "False"}]
            }
        }
    if w[:3] == ["run", "services", "update-traffic"]:
        rev, _, pct = str(opt(args, "--to-revisions")).partition("=")
        g["services"][w[3]]["traffic"] = {rev: int(pct)}
        return None
    if w[:3] == ["run", "services", "add-iam-policy-binding"]:
        return {"bindings": [{"members": ["allUsers"], "role": "roles/run.invoker"}]}
    if w[:4] == ["run", "services", "logs", "read"]:
        return f"2026-12-05 10:00:00 {w[4]} started\n"
    if w[:3] in (["run", "services", "delete"], ["run", "jobs", "delete"]):
        if g["services" if w[1] == "services" else "jobs"].pop(w[3], None) is None:
            raise Fail(f"ERROR: Service [{w[3]}] could not be found.", 1)
        return None
    if w[:2] == ["storage", "cp"]:
        src, dest = w[2], w[3]
        if src.startswith("gs://"):
            obj = src.removeprefix("gs://")
            if obj not in g["objects"]:
                raise Fail("ERROR: (gcloud.storage.cp) The following URLs matched no objects", 1)
            Path(dest).write_bytes(g["objects"][obj].encode())
        else:
            g["objects"][dest.removeprefix("gs://")] = Path(src).read_bytes().decode()
        return None
    if w[:2] == ["storage", "rm"]:
        g["objects"].pop(w[2].removeprefix("gs://"), None)
        return None
    raise Fail(f"fakecloud: unsupported gcloud call {w}", 2)


def docker(st: dict[str, Any], args: list[str]) -> Any:
    if args[:1] == ["login"]:
        st.setdefault("docker_logins", []).append([opt(args, "--username"), sys.stdin.read()])
        return "Login Succeeded"
    return None


def main() -> int:
    cli, state_path, args = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
    st = load(state_path)
    st["calls"].append([cli, *args])
    try:
        if st.get("logged_out") and cli != "docker":
            raise Fail(
                {
                    "aws": "Error when retrieving token from sso: Token has expired and refresh failed",
                    "az": "ERROR: Please run 'az login' to setup account.",
                    "gcloud": "ERROR: (gcloud) You do not currently have an active account selected.",
                }[cli],
                1,
            )
        joined = " ".join([cli, *words(args)])
        for prefix, message in st.get("fail", {}).items():
            if joined.startswith(prefix):
                raise Fail(message, 1)
        out = {"aws": aws, "az": az, "gcloud": gcloud, "docker": docker}[cli](st, args)
    except Fail as exc:
        save(state_path, st)
        sys.stderr.write(str(exc) + "\n")
        return exc.code
    save(state_path, st)
    if out is not None:
        sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
