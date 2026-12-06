"""The ``aws-ecs`` provider: Amazon ECS on Fargate through the official ``aws`` CLI (v2).

What it needs (created once by you, then named with ``env_aws_ecs_configure``): an ECS cluster, subnets and a
security group, a task execution role (pulls from ECR, reads the app secret, writes logs), a task role (the
backup helper writes to the S3 bucket), a managed PostgreSQL (RDS) reachable from the subnets, and optionally
an Application Load Balancer target group per public service. Log in with ``aws sso login`` (or any profile
the CLI knows); the provider never handles credentials.

Per deploy:

* images are pushed to ECR repositories ``<project>-<component>`` (created on first use, scan on push);
* the environment's secrets go into one Secrets Manager secret ``sdlc-forge/<project>/<env>`` (JSON) that the
  task definitions reference key by key; plain settings are task-definition environment variables;
* task definitions ``<project>-<env>-backend`` / ``-frontend`` are registered, the migration runs as a one-off
  Fargate task (the backend task definition with the pack's migrate command) and must exit 0;
* services are created or updated with the deployment circuit breaker on and ECS Service Connect, which gives
  the backend the name ``backend:8000`` inside the namespace: the frontend's nginx proxy works unchanged;
* health: ``aws ecs wait services-stable``, the rollout state, then ``/healthz`` on the environment URL (the
  load balancer) when there is one.

Rollback: task-definition ARNs are remembered per version and settings fingerprint, so rolling back to a
version deployed before is an ``update-service`` to its task definitions, without a new migration.

Backups: a one-off Fargate task (``alpine`` + ``postgresql16-client`` + ``aws-cli``) runs pg_dump against RDS
and
copies the dump to ``s3://<backup_bucket>/sdlc-forge/<project>/``; this machine downloads it and deletes the
object. Restore runs the same in reverse."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import cloud, packs

DBTOOL_IMAGE = "public.ecr.aws/docker/library/alpine:3.20"
DBTOOL = cloud.dbtool_script(
    setup="apk add --no-cache postgresql16-client aws-cli >/dev/null",
    upload='aws s3 cp "$f" "s3://$SDLC_BUCKET/$SDLC_KEY" --only-show-errors',
    download='aws s3 cp "s3://$SDLC_BUCKET/$SDLC_KEY" "$f" --only-show-errors',
)
_REGION = r"[a-z]{2}(-gov|-iso[a-z]*)?-[a-z]+-\d"
_ARN_ROLE = r"arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]{1,200}"
_ARN_TG = r"arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:\d{12}:targetgroup/[\w-]{1,32}/[0-9a-f]{16}"
_PORTS = {"backend": 8000, "frontend": 8080}
_USERS = {"backend": "10001", "frontend": "101"}


def validate(
    *,
    region: str,
    cluster: str,
    subnets: list[str],
    security_groups: list[str],
    execution_role_arn: str,
    task_role_arn: str,
    db_host: str,
    backup_bucket: str | None,
    target_groups: dict[str, str] | None,
    service_connect_namespace: str | None,
    assign_public_ip: bool,
    cpu: int,
    memory: int,
    desired_count: int,
    db_port: int = 5432,
) -> dict[str, Any]:
    if not subnets or not security_groups:
        raise SDLCError("give at least one subnet (subnet-...) and one security group (sg-...)")
    for s in subnets:
        cloud.plain_value("subnet", s, pattern=r"subnet-[0-9a-f]{8,17}")
    for g in security_groups:
        cloud.plain_value("security group", g, pattern=r"sg-[0-9a-f]{8,17}")
    tgs = dict(target_groups or {})
    for comp, arn in tgs.items():
        if comp not in _PORTS:
            raise SDLCError("target_groups keys are backend and/or frontend")
        cloud.plain_value(f"target group for {comp}", arn, pattern=_ARN_TG)
    if (cpu, memory) not in {(256, 512), (256, 1024), (512, 1024), (512, 2048), (1024, 2048), (1024, 4096)}:
        raise SDLCError(
            "cpu/memory is a Fargate size: 256/512, 256/1024, 512/1024, 512/2048, 1024/2048, 1024/4096"
        )
    if not 1 <= desired_count <= 20:
        raise SDLCError("desired_count is 1-20")
    if not 1 <= db_port <= 65535:
        raise SDLCError("db_port is 1-65535")
    return {
        "region": cloud.plain_value("region", region, pattern=_REGION),
        "cluster": cloud.plain_value("cluster", cluster, pattern=r"[A-Za-z0-9_-]{1,255}"),
        "subnets": list(subnets),
        "security_groups": list(security_groups),
        "execution_role_arn": cloud.plain_value("execution_role_arn", execution_role_arn, pattern=_ARN_ROLE),
        "task_role_arn": cloud.plain_value("task_role_arn", task_role_arn, pattern=_ARN_ROLE),
        "db_host": cloud.db_host(db_host),
        "db_port": db_port,
        "backup_bucket": cloud.plain_value(
            "backup_bucket", backup_bucket, required=False, pattern=r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
        )
        or None,
        "target_groups": tgs,
        "service_connect_namespace": cloud.plain_value(
            "service_connect_namespace",
            service_connect_namespace,
            required=False,
            pattern=r"[A-Za-z0-9.:/_-]{1,1024}",
        )
        or None,
        "assign_public_ip": bool(assign_public_ip),
        "cpu": cpu,
        "memory": memory,
        "desired_count": desired_count,
    }


class EcsProvider(cloud.CloudProvider):
    # ECS rolling update: new tasks start before old ones stop (100%/200%), with the circuit breaker
    strategies = ("rolling",)
    name = "aws-ecs"
    cli = "aws"
    key = "aws-ecs"
    configure_tool = "env_aws_ecs_configure"
    _account: str | None = None

    def _r(self) -> list[str]:
        return ["--region", self.cfg["region"], "--output", "json"]

    def _log_group(self) -> str:
        return f"/sdlc-forge/{self.names()['base']}"

    def _secret_name(self) -> str:
        return f"sdlc-forge/{self.project.slug}/{self.env.name}"

    async def check(self) -> dict[str, Any]:
        cfg = self.cfg
        who = await self.run_json(
            "sts",
            "get-caller-identity",
            *self._r(),
            what="aws sts get-caller-identity (is the CLI logged in?)",
        )
        self._account = str(who.get("Account") or "")
        found = await self.run_json(
            "ecs",
            "describe-clusters",
            "--clusters",
            cfg["cluster"],
            *self._r(),
            what="describing the ECS cluster",
        )
        clusters = [c for c in found.get("clusters", []) if c.get("status") == "ACTIVE"]
        if not clusters:
            raise SDLCError(f"ECS cluster {cfg['cluster']!r} is not active in {cfg['region']}")
        return {"target": f"aws-ecs {cfg['region']}/{cfg['cluster']}", "account": self._account}

    async def registry(self) -> str:
        if not self._account:
            await self.check()
        host = f"{self._account}.dkr.ecr.{self.cfg['region']}.amazonaws.com"
        for comp in cloud.components(self.project):
            repo = f"{self.project.slug}-{comp}"
            res = await self.run("ecr", "describe-repositories", "--repository-names", repo, *self._r())
            if not res.ok:
                if "RepositoryNotFoundException" not in (res.stderr + res.stdout):
                    raise SDLCError(f"describing ECR repository {repo} failed: {cloud.err(res)}")
                await self.run_json(
                    "ecr",
                    "create-repository",
                    "--repository-name",
                    repo,
                    "--image-scanning-configuration",
                    "scanOnPush=true",
                    "--image-tag-mutability",
                    "IMMUTABLE",
                    *self._r(),
                    what=f"creating ECR repository {repo}",
                    confirmed=True,
                )
        token = await self.run(
            "ecr", "get-login-password", "--region", self.cfg["region"], secret_output=True
        )
        if not token.ok or not token.stdout.strip():
            raise SDLCError(f"aws ecr get-login-password failed: {cloud.err(token)}")
        self.runner.redactor.register([token.stdout.strip()])
        login = await self.runner.run(
            ["docker", "login", "--username", "AWS", "--password-stdin", host],
            cwd=self.root,
            stdin=token.stdout.strip().encode(),
            timeout=120,
        )
        if not login.ok:
            raise SDLCError(f"docker login to {host} failed: {cloud.err(login)}")
        return host

    # -- secrets ---------------------------------------------------------------------------------------------
    async def _store_secrets(self, secrets: dict[str, str]) -> str:
        name = self._secret_name()
        with self.spec_file("secret.json", json.dumps(secrets)) as spec:
            found = await self.run("secretsmanager", "describe-secret", "--secret-id", name, *self._r())
            if found.ok:
                arn = str(json.loads(found.stdout)["ARN"])
                await self.run_json(
                    "secretsmanager",
                    "put-secret-value",
                    "--secret-id",
                    name,
                    "--secret-string",
                    f"file://{spec}",
                    *self._r(),
                    what="updating the app secret",
                    confirmed=True,
                )
                return arn
            if "ResourceNotFoundException" not in (found.stderr + found.stdout):
                raise SDLCError(f"describing secret {name} failed: {cloud.err(found)}")
            created = await self.run_json(
                "secretsmanager",
                "create-secret",
                "--name",
                name,
                "--secret-string",
                f"file://{spec}",
                "--description",
                f"SDLC Forge {self.project.slug} {self.env.name}",
                *self._r(),
                what="creating the app secret",
                confirmed=True,
            )
            return str(created["ARN"])

    async def _ensure_log_group(self) -> None:
        res = await self.run(
            "logs", "create-log-group", "--log-group-name", self._log_group(), *self._r(), confirmed=True
        )
        if not res.ok and "ResourceAlreadyExistsException" not in (res.stderr + res.stdout):
            raise SDLCError(f"creating log group {self._log_group()} failed: {cloud.err(res)}")

    # -- task definitions ----------------------------------------------------------------------------------
    def task_definition(
        self,
        comp: str,
        image: str,
        values: dict[str, str],
        secret_arn: str,
        version: str,
        fingerprint: str,
        *,
        family: str | None = None,
        command: list[str] | None = None,
    ) -> dict[str, Any]:
        cfg = self.cfg
        container: dict[str, Any] = {
            "name": comp,
            "image": image,
            "essential": True,
            "readonlyRootFilesystem": True,
            "mountPoints": [{"sourceVolume": "tmp", "containerPath": "/tmp"}],  # noqa: S108 - task volume
            "logConfiguration": {
                "logDriver": "awslogs",
                "options": {
                    "awslogs-group": self._log_group(),
                    "awslogs-region": cfg["region"],
                    "awslogs-stream-prefix": comp,
                },
            },
        }
        if comp in _PORTS:
            container["user"] = _USERS[comp]
            container["portMappings"] = [
                {"name": "http", "containerPort": _PORTS[comp], "protocol": "tcp", "appProtocol": "http"}
            ]
        if comp in ("backend", "dbtool"):
            plain = self.plain(values)
            if comp == "dbtool":
                plain = {k: v for k, v in plain.items() if k.startswith("PG")}
                plain["SDLC_BUCKET"] = cfg.get("backup_bucket") or ""
            container["environment"] = [{"name": k, "value": v} for k, v in sorted(plain.items())]
            keys = sorted(self.secret(values)) if comp == "backend" else ["POSTGRES_PASSWORD"]
            container["secrets"] = [
                {"name": "PGPASSWORD" if comp == "dbtool" else k, "valueFrom": f"{secret_arn}:{k}::"}
                for k in keys
            ]
        if command:
            container["command"] = command
        return {
            "family": family or self.names()[comp],
            "networkMode": "awsvpc",
            "requiresCompatibilities": ["FARGATE"],
            "cpu": str(cfg["cpu"]),
            "memory": str(cfg["memory"]),
            "executionRoleArn": cfg["execution_role_arn"],
            "taskRoleArn": cfg["task_role_arn"],
            "runtimePlatform": {"cpuArchitecture": "X86_64", "operatingSystemFamily": "LINUX"},
            "containerDefinitions": [container],
            "volumes": [{"name": "tmp"}],
            "tags": [
                {"key": "sdlc-forge:project", "value": self.project.slug},
                {"key": "sdlc-forge:env", "value": self.env.name},
                {"key": "sdlc-forge:version", "value": version},
                {"key": "sdlc-forge:fingerprint", "value": fingerprint},
            ],
        }

    async def _register(self, doc: dict[str, Any]) -> str:
        with self.spec_file(f"taskdef-{doc['family']}.json", json.dumps(doc)) as spec:
            out = await self.run_json(
                "ecs",
                "register-task-definition",
                "--cli-input-json",
                f"file://{spec}",
                *self._r(),
                what=f"registering task definition {doc['family']}",
                confirmed=True,
            )
        return str(out["taskDefinition"]["taskDefinitionArn"])

    def _network(self) -> dict[str, Any]:
        cfg = self.cfg
        return {
            "awsvpcConfiguration": {
                "subnets": cfg["subnets"],
                "securityGroups": cfg["security_groups"],
                "assignPublicIp": "ENABLED" if cfg.get("assign_public_ip") else "DISABLED",
            }
        }

    async def run_task(self, task_definition: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a one-off Fargate task and wait for it to stop -> {"ok", "id", "exit_code", "error"}."""
        cfg = self.cfg
        args = [
            "ecs",
            "run-task",
            "--cluster",
            cfg["cluster"],
            "--task-definition",
            task_definition,
            "--launch-type",
            "FARGATE",
            "--count",
            "1",
            "--started-by",
            "sdlc-forge",
        ]
        with (
            self.spec_file("network.json", json.dumps(self._network())) as net,
            self.spec_file("overrides.json", json.dumps(overrides or {"containerOverrides": []})) as ov,
        ):
            started = await self.run_json(
                *args,
                "--network-configuration",
                f"file://{net}",
                "--overrides",
                f"file://{ov}",
                *self._r(),
                what="starting the one-off task",
                confirmed=True,
            )
        if started.get("failures") or not started.get("tasks"):
            return {"ok": False, "error": f"run-task failed: {started.get('failures')}"}
        arn = str(started["tasks"][0]["taskArn"])
        waited = await self.run(
            "ecs",
            "wait",
            "tasks-stopped",
            "--cluster",
            cfg["cluster"],
            "--tasks",
            arn,
            "--region",
            cfg["region"],
            timeout=1900,
        )
        desc = await self.run_json(
            "ecs",
            "describe-tasks",
            "--cluster",
            cfg["cluster"],
            "--tasks",
            arn,
            *self._r(),
            what="describing the task",
        )
        task = (desc.get("tasks") or [{}])[0]
        container = (task.get("containers") or [{}])[0]
        code = container.get("exitCode")
        ok = waited.ok and code == 0
        return {
            "ok": ok,
            "id": arn,
            "exit_code": code,
            **(
                {}
                if ok
                else {"error": container.get("reason") or task.get("stoppedReason") or cloud.err(waited)}
            ),
        }

    # -- services ------------------------------------------------------------------------------------------
    async def _describe_services(self) -> dict[str, dict[str, Any]]:
        names = self.names()
        wanted = [names[c] for c in cloud.components(self.project)]
        out = await self.run_json(
            "ecs",
            "describe-services",
            "--cluster",
            self.cfg["cluster"],
            "--services",
            *wanted,
            *self._r(),
            what="describing services",
        )
        return {s["serviceName"]: s for s in out.get("services", []) if s.get("status") != "INACTIVE"}

    def _service_spec(self, comp: str, task_definition: str) -> dict[str, Any]:
        cfg = self.cfg
        sc: dict[str, Any] = {"enabled": True}
        if cfg.get("service_connect_namespace"):
            sc["namespace"] = cfg["service_connect_namespace"]
        if comp == "backend":
            sc["services"] = [
                {
                    "portName": "http",
                    "discoveryName": "backend",
                    "clientAliases": [{"port": 8000, "dnsName": "backend"}],
                }
            ]
        spec: dict[str, Any] = {
            "cluster": cfg["cluster"],
            "serviceName": self.names()[comp],
            "taskDefinition": task_definition,
            "desiredCount": cfg["desired_count"],
            "launchType": "FARGATE",
            "networkConfiguration": self._network(),
            "deploymentConfiguration": {
                "deploymentCircuitBreaker": {"enable": True, "rollback": False},
                "minimumHealthyPercent": 100,
                "maximumPercent": 200,
            },
            "serviceConnectConfiguration": sc,
            "enableExecuteCommand": False,
            "propagateTags": "TASK_DEFINITION",
        }
        tg = (cfg.get("target_groups") or {}).get(comp)
        if tg:
            spec["loadBalancers"] = [
                {"targetGroupArn": tg, "containerName": comp, "containerPort": _PORTS[comp]}
            ]
            spec["healthCheckGracePeriodSeconds"] = 30
        return spec

    async def _roll(self, task_definitions: dict[str, str]) -> list[str]:
        """Create or update every service; returns problems."""
        existing = await self._describe_services()
        problems = []
        for comp, td in task_definitions.items():
            name = self.names()[comp]
            if name in existing:
                res = await self.run(
                    "ecs",
                    "update-service",
                    "--cluster",
                    self.cfg["cluster"],
                    "--service",
                    name,
                    "--task-definition",
                    td,
                    "--desired-count",
                    str(self.cfg["desired_count"]),
                    *self._r(),
                    confirmed=True,
                )
            else:
                with self.spec_file(f"service-{comp}.json", json.dumps(self._service_spec(comp, td))) as spec:
                    res = await self.run(
                        "ecs",
                        "create-service",
                        "--cli-input-json",
                        f"file://{spec}",
                        *self._r(),
                        confirmed=True,
                    )
            if not res.ok:
                problems.append(f"{comp}: {cloud.err(res)}")
        return problems

    async def _wait_stable(self) -> tuple[bool, str]:
        names = [self.names()[c] for c in cloud.components(self.project)]
        res = await self.run(
            "ecs",
            "wait",
            "services-stable",
            "--cluster",
            self.cfg["cluster"],
            "--services",
            *names,
            "--region",
            self.cfg["region"],
            timeout=900,
        )
        services = await self._describe_services()
        failed = [
            f"{n}: rollout {d.get('rolloutState')} ({d.get('rolloutStateReason', '')})"
            for n, s in services.items()
            for d in (s.get("deployments") or [])[:1]
            if d.get("rolloutState") == "FAILED"
        ]
        if failed or not res.ok:
            return False, "; ".join(failed) or f"services did not become stable: {cloud.err(res)}"
        return True, ""

    def _remembered(self) -> dict[str, Any]:
        return dict((self.env.config or {}).get("aws-ecs-revisions") or {})

    def _remember(self, version: str, fingerprint: str, tds: dict[str, str]) -> None:
        known = self._remembered()
        known[version] = {"fingerprint": fingerprint, "task_definitions": tds}
        keep = dict(list(known.items())[-10:])
        self.env.config = {**(self.env.config or {}), "aws-ecs-revisions": keep}

    async def up(self, version: str) -> dict[str, Any]:
        target = await self.check()
        self.registry_host = f"{self._account}.dkr.ecr.{self.cfg['region']}.amazonaws.com"
        values = self.values(version)
        comps = cloud.components(self.project)
        images = {c: self.image(c, version) for c in comps}
        fingerprint = cloud.config_hash(version, values, images, self.cfg)
        known = self._remembered().get(version)
        switched = bool(known and known.get("fingerprint") == fingerprint)
        if switched:
            # Rollback / repeat: these task definitions ran before with exactly these settings.
            tds = dict(known["task_definitions"])  # type: ignore[index]
        else:
            await self._ensure_log_group()
            secret_arn = await self._store_secrets(self.secret(values))
            tds = {
                c: await self._register(
                    self.task_definition(c, images[c], values, secret_arn, version, fingerprint)
                )
                for c in comps
            }
            migrate = packs.backend_pack(self.project).container_migrate
            mig = await self.run_task(
                tds["backend"], {"containerOverrides": [{"name": "backend", "command": list(migrate)}]}
            )
            if not mig["ok"]:
                return {
                    "healthy": False,
                    "reason": f"migration task failed: {mig.get('error')} (exit {mig.get('exit_code')})",
                    "task": mig.get("id"),
                    "services": await self.status(),
                }
        problems = await self._roll(tds)
        if problems:
            return {"healthy": False, "reason": "; ".join(problems), "services": await self.status()}
        stable, why = await self._wait_stable()
        healthy = stable and (not self.env.url or await cloud.wait_http(self.env.url, 120))
        if healthy and not switched:
            self._remember(version, fingerprint, tds)
        return {
            "healthy": healthy,
            "target": target["target"],
            "task_definitions": tds,
            "switched_task_definitions": switched,
            "services": await self.status(),
            **({} if healthy else {"reason": why or f"{self.env.url} did not answer /healthz"}),
        }

    async def status(self) -> list[dict[str, Any]]:
        try:
            services = await self._describe_services()
        except SDLCError:
            return []
        by_name = {v: k for k, v in self.names().items()}
        out = []
        for name, svc in services.items():
            dep = (svc.get("deployments") or [{}])[0]
            running, desired = svc.get("runningCount", 0), svc.get("desiredCount", 0)
            out.append(
                {
                    "service": by_name.get(name, name),
                    "state": "running" if running else ("stopped" if not desired else "starting"),
                    "health": "healthy"
                    if desired and running >= desired and dep.get("rolloutState") == "COMPLETED"
                    else str(dep.get("rolloutState") or "").lower(),
                    "running": running,
                    "desired": desired,
                    "task_definition": svc.get("taskDefinition"),
                }
            )
        return out

    async def logs(self, service: str | None, lines: int) -> list[str]:
        out: list[str] = []
        for comp in [service] if service else cloud.components(self.project):
            res = await self.run(
                "logs",
                "tail",
                self._log_group(),
                "--since",
                "1h",
                "--format",
                "short",
                "--log-stream-name-prefix",
                comp,
                "--region",
                self.cfg["region"],
                timeout=120,
            )
            if res.ok:
                out += [f"{comp} | {line}" for line in res.stdout.splitlines()[-lines:]]
        return out[-lines:]

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        services = await self._describe_services()
        problems = []
        for name in services:
            if remove_volumes:
                res = await self.run(
                    "ecs",
                    "delete-service",
                    "--cluster",
                    self.cfg["cluster"],
                    "--service",
                    name,
                    "--force",
                    *self._r(),
                    confirmed=True,
                )
            else:
                res = await self.run(
                    "ecs",
                    "update-service",
                    "--cluster",
                    self.cfg["cluster"],
                    "--service",
                    name,
                    "--desired-count",
                    "0",
                    *self._r(),
                    confirmed=True,
                )
            if not res.ok:
                problems.append(f"{name}: {cloud.err(res)}")
        return {
            "ok": not problems,
            "env": self.env.name,
            "services": sorted(services),
            "volumes_removed": False,
            "note": "the managed database (RDS) is never deleted by SDLC Forge"
            + ("; services deleted" if remove_volumes else "; services scaled to 0 tasks"),
            **({"errors": problems} if problems else {}),
        }

    # -- backup helper -----------------------------------------------------------------------------------
    async def run_dbtool(self, op: str, key: str) -> dict[str, Any]:
        values = self.values(self.project.version)
        secret_arn = await self._store_secrets(self.secret(values))
        await self._ensure_log_group()
        doc = self.task_definition(
            "dbtool",
            DBTOOL_IMAGE,
            values,
            secret_arn,
            "dbtool",
            "dbtool",
            family=self.names()["dbtool"],
            command=["sh", "-c", DBTOOL],
        )
        td = await self._register(doc)
        env = [{"name": "SDLC_OP", "value": op}, {"name": "SDLC_KEY", "value": key}]
        return await self.run_task(td, {"containerOverrides": [{"name": "dbtool", "environment": env}]})

    def _s3(self, key: str) -> str:
        return f"s3://{self.cfg['backup_bucket']}/{key}"

    async def download(self, key: str, dest: Path) -> Any:
        rel = dest.relative_to(self.root).as_posix()
        return await self.run(
            "s3",
            "cp",
            self._s3(key),
            rel,
            "--only-show-errors",
            "--region",
            self.cfg["region"],
            timeout=1800,
            confirmed=True,
        )

    async def upload(self, src: Path, key: str) -> Any:
        rel = src.resolve().relative_to(self.root.resolve()).as_posix()
        return await self.run(
            "s3",
            "cp",
            rel,
            self._s3(key),
            "--only-show-errors",
            "--region",
            self.cfg["region"],
            timeout=1800,
            confirmed=True,
        )

    async def delete_object(self, key: str) -> Any:
        return await self.run(
            "s3", "rm", self._s3(key), "--only-show-errors", "--region", self.cfg["region"], confirmed=True
        )
