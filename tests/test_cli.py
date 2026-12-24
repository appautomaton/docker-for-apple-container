from __future__ import annotations

import fcntl
import json
import os
import pty
import signal
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCKER = ROOT / "bin" / "docker"


FAKE_CONTAINER = f"#!{sys.executable}\n" + r"""
import json
import os
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_CONTAINER_STATE"])
CALL_LOG = os.environ.get("FAKE_CONTAINER_CALL_LOG")


def load():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"containers": {}}


def save(data):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data))


def take(args, i):
    if "=" in args[i] and args[i].startswith("--"):
        return args[i].split("=", 1)[1], i + 1
    return args[i + 1], i + 2


def omit_path(item, path):
    parts = path.split(".")
    current = item
    for part in parts[:-1]:
        current = current.get(part)
        if not isinstance(current, dict):
            return
    current.pop(parts[-1], None)


def image_record(reference):
    fill = "b" if "multi" not in reference else "c"
    digest = "sha256:" + fill * 64
    entrypoint = ["docker-entrypoint.sh"]
    variants = []
    for arch in ("arm64", "amd64"):
        variant_entrypoint = (
            [f"/{arch}-entrypoint"] if "multi" in reference else entrypoint
        )
        variants.append(
            {
                "digest": "sha256:" + ("d" if arch == "arm64" else "e") * 64,
                "platform": {"os": "linux", "architecture": arch},
                "size": 12345678,
                "config": {
                    "architecture": arch,
                    "os": "linux",
                    "created": "2026-01-02T03:04:05Z",
                    "config": {
                        "Entrypoint": variant_entrypoint,
                        "Cmd": ["serve"],
                        "Env": ["PATH=/usr/bin", "APP_ENV=production"],
                        "WorkingDir": "/app",
                        "User": "1000:1000",
                        "Labels": {"org.example.role": "app"},
                    },
                    "rootfs": {
                        "type": "layers",
                        "diff_ids": ["sha256:" + "f" * 64],
                    },
                },
            }
        )
    return {
        "id": digest,
        "configuration": {
            "name": reference,
            "creationDate": "2026-01-02T03:04:05Z",
            "descriptor": {
                "digest": digest,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "size": 12345678,
            },
        },
        "variants": variants,
    }


def memory_bytes(value):
    units = {
        "K": 1024,
        "M": 1024**2,
        "G": 1024**3,
        "T": 1024**4,
        "P": 1024**5,
    }
    suffix = value[-1:].upper()
    return int(value[:-1]) * units[suffix] if suffix in units else int(value)


def mount_record(value):
    fields = {}
    flags = set()
    for part in value.split(","):
        if "=" in part:
            key, val = part.split("=", 1)
            fields[key] = val
        else:
            flags.add(part)
    mount_type = fields.get("type", "bind")
    source = fields.get("source", "tmpfs" if mount_type == "tmpfs" else "")
    if mount_type == "tmpfs":
        encoded_type = {"tmpfs": {}}
    elif mount_type == "volume":
        encoded_type = {"volume": {"name": source}}
    else:
        encoded_type = {"virtiofs": {}}
    options = ["ro"] if "readonly" in flags else []
    return {
        "type": encoded_type,
        "source": source,
        "destination": fields.get("target", ""),
        "options": options,
    }


def publish_record(value):
    base, _, proto = value.partition("/")
    protocol = proto or "tcp"
    parts = base.split(":")
    if len(parts) == 2:
        host_ip = "0.0.0.0"
        host_port, container_port = parts
    else:
        host_ip, host_port, container_port = parts[-3:]
    return {
        "hostAddress": host_ip,
        "hostPort": int(host_port),
        "containerPort": int(container_port),
        "proto": protocol,
        "count": 1,
    }


args = sys.argv[1:]
if CALL_LOG:
    log = Path(CALL_LOG)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as handle:
        handle.write(json.dumps(args) + "\n")
created_mode = False
if args and args[0] == "create":
    created_mode = True
    args = ["run", "-d"] + args[1:]
if args == ["--version"]:
    print("container CLI version 1.8.0 (fake)")
    raise SystemExit(0)

if args[:2] == ["system", "status"]:
    print("apiserver is running")
    raise SystemExit(0)

if args[:2] == ["system", "df"]:
    print("SYSTEM-DF " + " ".join(args[2:]))
    raise SystemExit(0)

if args[:2] == ["image", "inspect"]:
    if "image_payload" in load():
        print(json.dumps(load()["image_payload"]))
        raise SystemExit(0)
    images = args[2:]
    print(json.dumps([image_record(image) for image in images]))
    raise SystemExit(0)

if args[:2] == ["image", "list"]:
    if "image_payload" in load():
        print(json.dumps(load()["image_payload"]))
        raise SystemExit(0)
    print(
        json.dumps(
            [
                image_record("example/app:1.0"),
                image_record("example/multi:latest"),
            ]
        )
    )
    raise SystemExit(0)

if args and args[0] == "build":
    if args[1:] == ["--help"]:
        print("fake container build help")
        raise SystemExit(0)
    Path(os.environ["FAKE_CONTAINER_BUILD_ARGS"]).write_text(json.dumps(args))
    print("built")
    raise SystemExit(0)

if args and args[0] == "run":
    data = load()
    name = None
    labels = {}
    networks = []
    image = None
    detach = False
    command = []
    environment = []
    working_dir = "/"
    user = "0:0"
    terminal = False
    mounts = []
    published_ports = []
    cpus = 4
    memory = 1024**3
    read_only = False
    use_init = False
    cap_add = []
    cap_drop = []
    shm_size = 0
    dns = {"nameservers": [], "searchDomains": [], "options": []}
    platform = {"os": "linux", "architecture": "arm64", "variant": ""}
    entrypoint = None
    i = 1
    value_opts = {
        "--name", "--label", "-w", "--workdir", "--cwd", "-e", "--env",
        "--mount", "--tmpfs", "--memory", "--cpus", "--user", "--cap-add",
        "--cap-drop", "--platform", "--publish", "-p", "--entrypoint",
        "--cidfile", "--dns", "--dns-option", "--dns-search", "--hostname",
        "--runtime", "--shm-size", "--ulimit", "--arch", "--network",
    }
    bool_opts = {"-d", "-i", "-t", "--init", "--rm", "--read-only", "--no-dns"}
    while i < len(args):
        arg = args[i]
        key = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if key in bool_opts:
            if key == "-d":
                detach = True
            elif key == "-t":
                terminal = True
            elif key == "--init":
                use_init = True
            elif key == "--read-only":
                read_only = True
            i += 1
            continue
        if key in value_opts:
            value, i = take(args, i)
            if key == "--cpus" and "." in value:
                print("fake container rejected decimal cpus", file=sys.stderr)
                raise SystemExit(64)
            if key == "--name":
                name = value
            if key == "--label":
                k, _, v = value.partition("=")
                labels[k] = v
            if key == "--network":
                networks.append(value)
            if key in ("-e", "--env"):
                environment.append(value)
            if key in ("-w", "--workdir", "--cwd"):
                working_dir = value
            if key == "--user":
                user = value
            if key == "--mount":
                mounts.append(mount_record(value))
            if key == "--tmpfs":
                mounts.append(
                    {
                        "type": {"tmpfs": {}},
                        "source": "tmpfs",
                        "destination": value,
                        "options": [],
                    }
                )
            if key == "--memory":
                memory = memory_bytes(value)
            if key == "--cpus":
                cpus = int(value)
            if key == "--cap-add":
                cap_add.append(value)
            if key == "--cap-drop":
                cap_drop.append(value)
            if key in ("--publish", "-p"):
                published_ports.append(publish_record(value))
            if key == "--dns":
                dns["nameservers"].append(value)
            if key == "--dns-search":
                dns["searchDomains"].append(value)
            if key == "--dns-option":
                dns["options"].append(value)
            if key == "--shm-size":
                shm_size = memory_bytes(value)
            if key == "--platform":
                os_name, arch, *variant = value.split("/")
                platform = {
                    "os": os_name,
                    "architecture": arch,
                    "variant": variant[0] if variant else "",
                }
            if key == "--entrypoint":
                entrypoint = value
            continue
        image = arg
        command = args[i + 1:]
        break
    if not detach:
        print("RUN " + (image or "") + " " + " ".join(command))
        raise SystemExit(0)
    if not name:
        name = "fake-" + str(len(data["containers"]))
    if not networks:
        networks = ["default"]
    host = len(data["containers"]) + 2
    executable = entrypoint or (command[0] if command else "/bin/sh")
    process_args = command if entrypoint else command[1:]
    if user.replace(":", "").isdigit():
        uid, _, gid = user.partition(":")
        encoded_user = {"id": {"uid": int(uid), "gid": int(gid or uid)}}
    else:
        encoded_user = {"raw": {"userString": user}}
    data["containers"][name] = {
        "id": name,
        "configuration": {
            "id": name,
            "labels": labels,
            "image": {
                "reference": image or "",
                "descriptor": {"digest": "sha256:" + "a" * 64},
            },
            "initProcess": {
                "executable": executable,
                "arguments": process_args,
                "environment": environment,
                "workingDirectory": working_dir,
                "terminal": terminal,
                "user": encoded_user,
                "supplementalGroups": [],
                "rlimits": [],
            },
            "mounts": mounts,
            "publishedPorts": published_ports,
            "resources": {
                "cpus": cpus,
                "memoryInBytes": memory,
                "cpuOverhead": 1,
            },
            "dns": dns,
            "platform": platform,
            "readOnly": read_only,
            "useInit": use_init,
            "capAdd": cap_add,
            "capDrop": cap_drop,
            "shmSize": shm_size,
            "creationDate": "2026-01-01T00:00:00Z",
        },
        "status": {
            "state": "stopped" if created_mode else "running",
            "startedDate": None if created_mode else "2026-01-01T00:00:05Z",
            "networks": [
                {
                    "network": network,
                    "hostname": name,
                    "ipv4Address": f"192.168.65.{host}/24",
                    "ipv4Gateway": "192.168.65.1",
                    "ipv6Address": f"fd00::{host}/64",
                    "macAddress": f"02:00:00:00:00:{host:02x}",
                }
                for network in networks
            ],
        },
    }
    save(data)
    print(name)
    raise SystemExit(0)

if args and args[0] == "list":
    data = load()
    if "list_payload" in data:
        print(json.dumps(data["list_payload"]))
        raise SystemExit(0)
    if data.get("list_fail"):
        print("List failed", file=sys.stderr)
        raise SystemExit(1)
    include_all = "--all" in args
    rows = []
    for ident, item in data["containers"].items():
        if include_all or item["status"]["state"] == "running":
            row = json.loads(json.dumps(item))
            for path in (data.get("list_omit") or {}).get(ident, []):
                omit_path(row, path)
            rows.append(row)
    print(json.dumps(rows))
    raise SystemExit(0)

if args and args[0] == "inspect":
    data = load()
    ident = args[-1]
    if "inspect_payload" in data:
        print(json.dumps(data["inspect_payload"]))
        raise SystemExit(0)
    item = data["containers"].get(ident)
    if not item:
        print("No such container", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps([item]))
    raise SystemExit(0)

if args and args[0] == "exec":
    i = 1
    interactive = False
    while i < len(args):
        arg = args[i]
        if arg in ("-d", "--detach"):
            i += 1
        elif arg == "-i":
            interactive = True
            i += 1
        elif arg == "-t":
            i += 1
        elif arg in ("-e", "-w", "--user", "--env-file"):
            i += 2
        else:
            break
    ident = args[i]
    cmd = args[i + 1:]
    if ident not in load()["containers"]:
        print("No such container", file=sys.stderr)
        raise SystemExit(1)
    if interactive and cmd[-1:] == ["cat"]:
        sys.stdout.write(sys.stdin.read())
    else:
        print("EXEC " + " ".join(cmd))
    raise SystemExit(0)

if args and args[0] == "stop":
    data = load()
    ident = args[-1]
    data["containers"][ident]["status"]["state"] = "stopped"
    save(data)
    print(ident)
    raise SystemExit(0)

if args and args[0] == "start":
    data = load()
    ident = args[-1]
    data["containers"][ident]["status"]["state"] = "running"
    data["containers"][ident]["status"]["startedDate"] = "2026-01-01T00:00:05Z"
    if data.get("rotate_network_on_start"):
        host = int(data.get("next_restart_host", 50))
        for network in data["containers"][ident]["status"]["networks"]:
            prefix = network["ipv4Gateway"].rsplit(".", 1)[0]
            network["ipv4Address"] = f"{prefix}.{host}/24"
        data["next_restart_host"] = host + 1
        data["containers"][ident]["files"] = {
            "/etc/hosts": "127.0.0.1 localhost\n"
        }
    save(data)
    print(ident)
    raise SystemExit(0)

if args and args[0] == "rm":
    data = load()
    ident = args[-1]
    data["containers"].pop(ident, None)
    save(data)
    print(ident)
    raise SystemExit(0)

if args and args[0] == "logs":
    print("LOGS " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "copy":
    print("COPY " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "stats":
    print("STATS " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[:2] == ["image", "rm"]:
    print("IMAGE-RM " + " ".join(args[2:]))
    raise SystemExit(0)

if args and args[:2] == ["image", "pull"]:
    print("IMAGE-PULL " + " ".join(args[2:]))
    raise SystemExit(0)

if (
    args
    and len(args) >= 2
    and args[0] == "image"
    and args[1] in ("tag", "push", "save", "load")
):
    if args[1] == "save" and os.environ.get("FAKE_BINARY_SAVE") == "1":
        sys.stdout.buffer.write(b"\x1f\x8b\x08\x00\xff\xfe")
        sys.stdout.buffer.flush()
        raise SystemExit(0)
    print(args[1].upper() + " " + " ".join(args[2:]))
    raise SystemExit(0)

if args and args[:2] == ["image", "prune"]:
    print("IMAGE-PRUNE" + (" " + " ".join(args[2:]) if args[2:] else ""))
    raise SystemExit(0)

if args and args[0] == "kill":
    print("KILL " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "export":
    print("EXPORT " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "commit":
    print("COMMIT " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] in ("network", "volume"):
    print(args[0].upper() + " " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "registry":
    print("REGISTRY " + " ".join(args[1:]))
    raise SystemExit(0)

if args and args[0] == "prune":
    data = load()
    data["containers"] = {
        ident: item
        for ident, item in data.get("containers", {}).items()
        if item.get("status", {}).get("state") == "running"
    }
    save(data)
    print("PRUNE")
    raise SystemExit(0)

print("unsupported fake container args: " + " ".join(args), file=sys.stderr)
raise SystemExit(2)
"""


class ShimCLITestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake = self.root / "container"
        self.fake.write_text(FAKE_CONTAINER)
        self.fake.chmod(0o755)
        self.env = os.environ.copy()
        self.env.update(
            {
                "CONTAINER_DOCKER_SHIM_CONTAINER": str(self.fake),
                # Deliberately set: tests assert the stateless shim never creates it.
                "CONTAINER_DOCKER_SHIM_STATE_DIR": str(self.root / "shim-state"),
                "FAKE_CONTAINER_STATE": str(self.root / "fake-state.json"),
                "FAKE_CONTAINER_CALL_LOG": str(self.root / "fake-calls.jsonl"),
            }
        )

    def docker(
        self, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(DOCKER), *args],
            input=input_text,
            text=True,
            capture_output=True,
            env=self.env,
            check=False,
        )

    def container_calls(self) -> list[list[str]]:
        path = Path(self.env["FAKE_CONTAINER_CALL_LOG"])
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def clear_container_calls(self) -> None:
        Path(self.env["FAKE_CONTAINER_CALL_LOG"]).unlink(missing_ok=True)

    def update_fake_state(self, **updates: object) -> None:
        path = Path(self.env["FAKE_CONTAINER_STATE"])
        data = json.loads(path.read_text())
        data.update(updates)
        path.write_text(json.dumps(data))


class ContainerBinaryResolutionTests(ShimCLITestCase):
    """The container binary comes from the env override, else from PATH."""

    def test_path_lookup_used_when_override_unset(self) -> None:
        self.env.pop("CONTAINER_DOCKER_SHIM_CONTAINER", None)
        self.env["PATH"] = f"{self.root}{os.pathsep}{self.env.get('PATH', '')}"
        result = self.docker("ps")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_override_wins_over_path(self) -> None:
        self.env["CONTAINER_DOCKER_SHIM_CONTAINER"] = str(self.fake)
        empty = self.root / "empty"
        empty.mkdir()
        self.env["PATH"] = str(empty)
        result = self.docker("ps")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_not_found_reports_clear_error(self) -> None:
        self.env.pop("CONTAINER_DOCKER_SHIM_CONTAINER", None)
        empty = self.root / "empty"
        empty.mkdir()
        self.env["PATH"] = str(empty)
        result = self.docker("ps")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Apple container CLI not found", result.stderr)


class ContainerQueryTests(ShimCLITestCase):
    """Docker container-list subset backed by Apple list JSON.

    Docker behavior reference:
    https://docs.docker.com/reference/cli/docker/container/ls/
    """

    def run_container(self, name: str, *, label: str | None = None) -> None:
        args = ["run", "-d", "--name", name]
        if label is not None:
            args.extend(["--label", label])
        args.extend(["alpine", "sleep", "infinity"])
        result = self.docker(*args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_complete_list_rows_do_not_trigger_inspect(self) -> None:
        self.run_container("running", label="role=worker")
        created = self.docker("create", "--name", "created", "alpine", "true")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.clear_container_calls()

        running = self.docker("ps", "--format", "{{.ID}}")
        self.assertEqual(running.returncode, 0, running.stderr)
        self.assertEqual(running.stdout.strip(), "running")

        all_rows = self.docker(
            "ps",
            "-a",
            "--filter",
            "label=role=worker",
            "--format",
            "{{.ID}}\t{{.State}}",
        )
        self.assertEqual(all_rows.returncode, 0, all_rows.stderr)
        self.assertEqual(all_rows.stdout.strip(), "running\trunning")

        quiet = self.docker("ps", "-a", "--quiet")
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertEqual(quiet.stdout.splitlines(), ["running", "created"])

        self.assertEqual(
            self.container_calls(),
            [
                ["list", "--format", "json"],
                ["list", "--all", "--format", "json"],
                ["list", "--all", "--format", "json"],
            ],
        )

    def test_incomplete_list_rows_fail_without_inspect_fallback(self) -> None:
        paths = (
            "id",
            "configuration.image.reference",
            "status.state",
            "configuration.labels",
        )
        for path in paths:
            with self.subTest(path=path):
                self.clear_container_calls()
                Path(self.env["FAKE_CONTAINER_STATE"]).unlink(missing_ok=True)
                self.run_container("complete", label="role=worker")
                self.run_container("incomplete", label="role=worker")
                self.update_fake_state(list_omit={"incomplete": [path]})
                self.clear_container_calls()

                result = self.docker(
                    "ps",
                    "-a",
                    "--filter",
                    "label=role=worker",
                    "--format",
                    "{{.ID}}",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("expected Apple container 1.8.0", result.stderr)
                self.assertEqual(
                    self.container_calls(),
                    [
                        ["list", "--all", "--format", "json"],
                    ],
                )

    def test_other_list_schemas_are_rejected_without_exposing_payload(self) -> None:
        self.run_container("current")
        legacy = {"ID": "old", "Image": "alpine", "State": "running", "Labels": {}}
        for payload in [{"containers": []}, {"items": []}, [legacy], ["secret-fixture-value"]]:
            with self.subTest(payload=payload):
                self.update_fake_state(list_payload=payload)
                self.clear_container_calls()
                result = self.docker("ps", "-a")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("secret-fixture-value", result.stderr)
                self.assertEqual(self.container_calls(), [["list", "--all", "--format", "json"]])

    def test_direct_inspect_still_calls_apple_inspect(self) -> None:
        self.run_container("direct")
        self.clear_container_calls()

        result = self.docker(
            "inspect", "--format", "{{.State.Running}}", "direct"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "true")
        self.assertEqual(self.container_calls(), [["inspect", "direct"]])


class CLIContractTests(ShimCLITestCase):
    def _run_compose_member(self, name: str, service: str) -> None:
        result = self.docker(
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "com.docker.compose.project=gateway",
            "--label",
            f"com.docker.compose.service={service}",
            "--label",
            "com.docker.compose.container-number=1",
            "--label",
            "com.docker.compose.oneoff=False",
            "--network",
            "gateway_private",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_network_none_is_refused(self) -> None:
        result = self.docker(
            "run", "-d", "--network=none", "alpine", "sleep", "infinity"
        )
        self.assertEqual(result.returncode, 64)
        self.assertIn("no verified Apple container equivalent", result.stderr)

    def test_unsupported_command_is_explicit(self) -> None:
        # `diff` has no Apple container equivalent and stays refused.
        result = self.docker("diff", "abc")
        self.assertEqual(result.returncode, 64)
        self.assertIn("unsupported Docker command", result.stderr)

    def test_build_translates_to_apple_container_build(self) -> None:
        self.env["FAKE_CONTAINER_BUILD_ARGS"] = str(self.root / "build-args.json")
        result = self.docker(
            "build",
            "-f",
            "images/Dockerfile.py3.13-node22",
            "-t",
            "example/python-node:py3.13-node22",
            "--build-arg",
            "FOO=bar",
            "--target",
            "runtime",
            "--platform",
            "linux/arm64",
            "--no-cache",
            "--pull",
            "--progress",
            "plain",
            "--cpus",
            "1.0",
            "--memory",
            "2g",
            "images",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "built")
        args = json.loads((self.root / "build-args.json").read_text())
        self.assertEqual(
            args,
            [
                "build",
                "--file",
                "images/Dockerfile.py3.13-node22",
                "--tag",
                "example/python-node:py3.13-node22",
                "--build-arg",
                "FOO=bar",
                "--target",
                "runtime",
                "--platform",
                "linux/arm64",
                "--no-cache",
                "--pull",
                "--progress",
                "plain",
                "--cpus",
                "1",
                "--memory",
                "2G",
                "images",
            ],
        )

    def test_build_help_forwards_to_container_build_help(self) -> None:
        result = self.docker("build", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "fake container build help")

    def test_foreground_run_passes_through_output(self) -> None:
        result = self.docker(
            "run",
            "--rm",
            "example/python-node:py3.13-node22",
            "python",
            "--version",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "RUN example/python-node:py3.13-node22 python --version",
        )

    def test_shim_does_not_write_persistent_state(self) -> None:
        run = self.docker(
            "run",
            "-d",
            "--name",
            "stateless-test",
            "--label",
            "shim-test=1",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(run.returncode, 0, run.stderr)

        shim_state = self.root / "shim-state"
        self.assertFalse(
            shim_state.exists(), "shim must not write its own state directory"
        )

    def test_direct_apple_removal_does_not_leave_phantom_container(self) -> None:
        run = self.docker(
            "run",
            "-d",
            "--name",
            "stale-test",
            "--label",
            "shim-test=1",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(run.returncode, 0, run.stderr)

        fake_state = json.loads((self.root / "fake-state.json").read_text())
        fake_state["containers"].pop("stale-test")
        (self.root / "fake-state.json").write_text(json.dumps(fake_state))

        ps_ids = self.docker(
            "ps", "-a", "--filter", "label=shim-test=1", "--format", "{{.ID}}"
        )
        self.assertEqual(ps_ids.returncode, 0, ps_ids.stderr)
        self.assertEqual(ps_ids.stdout.strip(), "")

    def test_run_flags_apple_lacks_are_refused(self) -> None:
        for flag, value in (("--add-host", "db:10.0.0.1"), ("--hostname", "box")):
            result = self.docker(
                "run", "-d", flag, value, "alpine", "sleep", "infinity"
            )
            self.assertEqual(result.returncode, 64, f"{flag}: {result.stderr}")
            self.assertIn("Apple container", result.stderr)

    def test_logs_translates_tail_and_follow(self) -> None:
        result = self.docker("logs", "-f", "--tail", "100", "test-container")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "LOGS --follow -n 100 test-container")

    def test_logs_tail_all_omits_dash_n(self) -> None:
        result = self.docker("logs", "--tail", "all", "test-container")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "LOGS test-container")

    def test_logs_unsupported_flag_is_refused(self) -> None:
        result = self.docker("logs", "--since", "1h", "test-container")
        self.assertEqual(result.returncode, 64)

    def test_stats_no_stream_passes_through(self) -> None:
        result = self.docker("stats", "--no-stream", "test-container")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "STATS --no-stream test-container")

    def test_stats_go_template_format_is_refused(self) -> None:
        result = self.docker(
            "stats", "--format", "{{.CPUPerc}}", "test-container"
        )
        self.assertEqual(result.returncode, 64)
        self.assertIn("json|table|yaml|toml", result.stderr)

    def test_cp_basic_passes_through(self) -> None:
        result = self.docker("cp", "foo.txt", "test-container:/tmp/foo.txt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(), "COPY foo.txt test-container:/tmp/foo.txt"
        )

    def test_cp_archive_flag_is_refused(self) -> None:
        result = self.docker("cp", "-a", "foo.txt", "test-container:/tmp")
        self.assertEqual(result.returncode, 64)

    def test_restart_composes_stop_then_start(self) -> None:
        self.docker("run", "-d", "--name", "r1", "alpine", "sleep", "infinity")
        self.clear_container_calls()
        result = self.docker("restart", "r1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "r1")
        self.assertFalse(
            any(
                call[:1] in (["exec"], ["cp"], ["copy"])
                for call in self.container_calls()
            )
        )

    def test_start_refreshes_hosts_for_labeled_project(self) -> None:
        self._run_compose_member("cpa-manager", "cpa-manager-plus")
        self._run_compose_member("cli-proxy-api", "cli-proxy-api")
        self.docker("stop", "cpa-manager")
        self.update_fake_state(rotate_network_on_start=True, next_restart_host=50)
        self.clear_container_calls()

        result = self.docker("start", "cpa-manager")

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.container_calls()
        host_writes = [
            call for call in calls
            if call[:1] == ["exec"] and "/etc/hosts" in " ".join(call)
        ]
        self.assertEqual(len(host_writes), 2)
        for call in host_writes:
            self.assertEqual(call[1:3], ["--user", "0"])
        by_container = {call[3]: " ".join(call[4:]) for call in host_writes}
        self.assertIn("192.168.65.3 cli-proxy-api", by_container["cpa-manager"])
        self.assertIn(
            "192.168.65.50 cpa-manager-plus",
            by_container["cli-proxy-api"],
        )

    def test_start_leaves_non_compose_container_unchanged(self) -> None:
        self.docker("create", "--name", "plain", "alpine", "sleep", "infinity")
        self.clear_container_calls()

        result = self.docker("start", "plain")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(
            any(
                call[:1] in (["exec"], ["cp"], ["copy"])
                for call in self.container_calls()
            )
        )

    def test_restart_refreshes_hosts_for_labeled_project(self) -> None:
        self._run_compose_member("cpa-manager", "cpa-manager-plus")
        self._run_compose_member("cli-proxy-api", "cli-proxy-api")
        self.update_fake_state(rotate_network_on_start=True, next_restart_host=50)
        self.clear_container_calls()

        result = self.docker("restart", "cpa-manager")

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.container_calls()
        host_writes = [
            call for call in calls
            if call[:1] == ["exec"] and "/etc/hosts" in " ".join(call)
        ]
        self.assertEqual(len(host_writes), 2)
        for call in host_writes:
            self.assertEqual(call[1:3], ["--user", "0"])
        by_container = {call[3]: " ".join(call[4:]) for call in host_writes}
        self.assertIn("192.168.65.3 cli-proxy-api", by_container["cpa-manager"])
        self.assertIn(
            "192.168.65.50 cpa-manager-plus",
            by_container["cli-proxy-api"],
        )

    def test_restart_refreshes_once_after_multiple_containers(self) -> None:
        for name, service in (
            ("cpa-manager", "cpa-manager-plus"),
            ("cli-proxy-api", "cli-proxy-api"),
        ):
            self._run_compose_member(name, service)
        self.update_fake_state(rotate_network_on_start=True, next_restart_host=50)
        self.clear_container_calls()

        result = self.docker("restart", "cpa-manager", "cli-proxy-api")

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.container_calls()
        self.assertEqual(
            sum(call == ["list", "--all", "--format", "json"] for call in calls),
            1,
        )
        last_start = max(
            i for i, call in enumerate(calls) if call[:1] == ["start"]
        )
        first_injection = min(
            i for i, call in enumerate(calls) if call[:1] == ["exec"]
        )
        self.assertLess(last_start, first_injection)
        scripts = " ".join(" ".join(call) for call in calls if call[:1] == ["exec"])
        self.assertIn("192.168.65.50 cpa-manager-plus", scripts)
        self.assertIn("192.168.65.51 cli-proxy-api", scripts)

    def test_restart_warns_when_host_refresh_fails(self) -> None:
        self._run_compose_member("cpa-manager", "cpa-manager-plus")
        self.update_fake_state(list_fail=True)

        result = self.docker("restart", "cpa-manager")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "restart completed, but compose service discovery refresh failed",
            result.stderr,
        )

    def test_exec_forwards_detach_user_and_env_file(self) -> None:
        self.docker("run", "-d", "--name", "e1", "alpine", "sleep", "infinity")
        env_file = self.root / "exec.env"
        env_file.write_text("APP_ENV=production\n")
        self.clear_container_calls()

        result = self.docker(
            "exec",
            "--detach",
            "--user=1000:1000",
            "--env-file",
            str(env_file),
            "e1",
            "env",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.container_calls(),
            [
                [
                    "exec",
                    "--detach",
                    "--user",
                    "1000:1000",
                    "--env-file",
                    str(env_file),
                    "e1",
                    "env",
                ]
            ],
        )

    def test_start_forwards_attach_and_interactive(self) -> None:
        self.docker("create", "--name", "attached", "alpine", "cat")
        self.clear_container_calls()

        result = self.docker("start", "-ai", "attached")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.container_calls(),
            [["start", "--attach", "--interactive", "attached"]],
        )

        multiple = self.docker("start", "-a", "attached", "other")
        self.assertEqual(multiple.returncode, 64)
        self.assertIn("exactly one container", multiple.stderr)

    def test_stop_forwards_signal(self) -> None:
        self.docker("run", "-d", "--name", "s1", "alpine", "sleep", "infinity")
        self.clear_container_calls()

        result = self.docker("stop", "--signal=TERM", "s1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.container_calls(),
            [["stop", "--signal", "TERM", "s1"]],
        )

    def test_rmi_aliases_image_rm(self) -> None:
        result = self.docker("rmi", "alpine:latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "IMAGE-RM alpine:latest")

    def test_export_maps_output_flag(self) -> None:
        result = self.docker("export", "-o", "/tmp/x.tar", "r1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "EXPORT -o /tmp/x.tar r1")

    def test_login_delegates_to_registry(self) -> None:
        result = self.docker("login", "-u", "me", "reg.example.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(), "REGISTRY login --username me reg.example.com"
        )

    def test_login_password_flag_is_refused(self) -> None:
        result = self.docker("login", "-p", "secret", "reg.example.com")
        self.assertEqual(result.returncode, 64)
        self.assertIn("--password-stdin", result.stderr)

    def test_logout_delegates_to_registry(self) -> None:
        result = self.docker("logout", "reg.example.com")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "REGISTRY logout reg.example.com")

    def test_network_ls_passes_through(self) -> None:
        result = self.docker("network", "ls")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "NETWORK ls")

    def test_network_connect_is_refused(self) -> None:
        result = self.docker("network", "connect", "net1", "ctr1")
        self.assertEqual(result.returncode, 64)
        self.assertIn("subcommand", result.stderr)

    def test_network_ls_go_template_is_refused(self) -> None:
        result = self.docker("network", "ls", "--format", "{{.Name}}")
        self.assertEqual(result.returncode, 64)
        self.assertIn("json|table|yaml|toml", result.stderr)

    def test_volume_create_passes_through(self) -> None:
        result = self.docker("volume", "create", "vol1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "VOLUME create vol1")

    def test_system_prune_runs_apple_prunes(self) -> None:
        result = self.docker("system", "prune")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PRUNE", result.stdout)
        self.assertIn("IMAGE-PRUNE", result.stdout)
        self.assertIn("NETWORK prune", result.stdout)

    def test_system_prune_volumes_adds_volume_prune(self) -> None:
        result = self.docker("system", "prune", "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VOLUME prune", result.stdout)

    def test_system_df_forwards_apple_formats(self) -> None:
        result = self.docker("system", "df", "--format=json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "SYSTEM-DF --format json")

        template = self.docker("system", "df", "--format", "{{.Type}}")
        self.assertEqual(template.returncode, 64)
        self.assertIn("json|table|yaml|toml", template.stderr)

    def test_container_prune_is_noninteractive_and_rejects_filters(self) -> None:
        self.docker("run", "-d", "--name", "running", "alpine", "sleep", "infinity")
        self.docker("create", "--name", "stopped", "alpine", "true")

        result = self.docker("container", "prune", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads((self.root / "fake-state.json").read_text())
        self.assertIn("running", state["containers"])
        self.assertNotIn("stopped", state["containers"])

        filtered = self.docker(
            "container", "prune", "--filter", "until=24h"
        )
        self.assertEqual(filtered.returncode, 64)
        self.assertIn("filters are unsupported", filtered.stderr)

    def test_system_events_is_refused(self) -> None:
        result = self.docker("system", "events")
        self.assertEqual(result.returncode, 64)

    def test_info_reports_apple_driver(self) -> None:
        result = self.docker("info", "--format", "{{.Driver}}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "apple-container")

    def test_kill_passes_through(self) -> None:
        result = self.docker("kill", "-s", "TERM", "k1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "KILL -s TERM k1")

    def test_pull_forwards_to_image_pull(self) -> None:
        result = self.docker("pull", "alpine:latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "IMAGE-PULL alpine:latest")

    def test_create_maps_to_container_create(self) -> None:
        result = self.docker(
            "create",
            "--name",
            "c1",
            "--label",
            "shim-test=1",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "c1")
        # Apple reports a never-started container as stopped, translated to exited.
        ps_all = self.docker(
            "ps",
            "-a",
            "--filter",
            "label=shim-test=1",
            "--format",
            "{{.ID}}\t{{.State}}",
        )
        self.assertEqual(ps_all.stdout.strip(), "c1\texited")

    def test_create_detach_is_refused(self) -> None:
        result = self.docker("create", "-d", "alpine")
        self.assertEqual(result.returncode, 64)

    def test_create_storage_opt_probe_returns_125(self) -> None:
        result = self.docker("create", "--storage-opt", "size=10G", "alpine")
        self.assertEqual(result.returncode, 125)

    def test_tag_forwards_to_image_tag(self) -> None:
        result = self.docker("tag", "alpine:latest", "alpine:mine")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "TAG alpine:latest alpine:mine")

    def test_push_forwards_to_image_push(self) -> None:
        result = self.docker("push", "reg.example.com/img:tag")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "PUSH reg.example.com/img:tag")

    def test_save_forwards_to_image_save(self) -> None:
        result = self.docker("save", "-o", "/tmp/img.tar", "alpine:latest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "SAVE -o /tmp/img.tar alpine:latest")

    def test_load_forwards_to_image_load(self) -> None:
        result = self.docker("load", "-i", "/tmp/img.tar")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "LOAD -i /tmp/img.tar")

    def test_inline_equals_options_do_not_loop_across_commands(self) -> None:
        run_res = self.docker(
            "run",
            "-d",
            "--name=eq-run",
            "--label=env=test",
            "--workdir=/work",
            "--env=FOO=bar",
            "--memory=256m",
            "--cpus=2.0",
            "--user=1000:1000",
            "--network=appnet",
            "--publish=127.0.0.1:8080:80",
            "alpine:latest",
            "sleep",
            "30",
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        self.assertEqual(run_res.stdout.strip(), "eq-run")

        create_res = self.docker("create", "--name=eq-create", "alpine:latest", "true")
        self.assertEqual(create_res.returncode, 0, create_res.stderr)
        self.assertEqual(create_res.stdout.strip(), "eq-create")

        build_args_file = self.root / "build-args.json"
        self.env["FAKE_CONTAINER_BUILD_ARGS"] = str(build_args_file)
        build_res = self.docker(
            "build",
            "--tag=myimg:1",
            "--file=Dockerfile.dev",
            "--memory=1g",
            "--cpus=2",
            "--output=type=oci",
            "--build-arg=A=1",
            ".",
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr)
        recorded_build = json.loads(build_args_file.read_text())
        self.assertEqual(
            recorded_build,
            [
                "build",
                "--tag",
                "myimg:1",
                "--file",
                "Dockerfile.dev",
                "--memory",
                "1G",
                "--cpus",
                "2",
                "--output",
                "type=oci",
                "--build-arg",
                "A=1",
                ".",
            ],
        )

        logs_res = self.docker("logs", "--tail=50", "eq-run")
        self.assertEqual(logs_res.returncode, 0, logs_res.stderr)
        self.assertEqual(logs_res.stdout.strip(), "LOGS -n 50 eq-run")

        logs_all = self.docker("logs", "--tail=all", "eq-run")
        self.assertEqual(logs_all.returncode, 0, logs_all.stderr)
        self.assertEqual(logs_all.stdout.strip(), "LOGS eq-run")

        stats_res = self.docker("stats", "--format=json", "eq-run")
        self.assertEqual(stats_res.returncode, 0, stats_res.stderr)
        self.assertEqual(stats_res.stdout.strip(), "STATS --format json eq-run")

        restart_res = self.docker("restart", "--time=5", "eq-run")
        self.assertEqual(restart_res.returncode, 0, restart_res.stderr)

        export_res = self.docker("export", "--output=/tmp/out.tar", "eq-run")
        self.assertEqual(export_res.returncode, 0, export_res.stderr)
        self.assertEqual(export_res.stdout.strip(), "EXPORT -o /tmp/out.tar eq-run")

        login_res = self.docker("login", "--username=alice", "--password-stdin", "ghcr.io")
        self.assertEqual(login_res.returncode, 0, login_res.stderr)
        self.assertEqual(
            login_res.stdout.strip(),
            "REGISTRY login --username alice --password-stdin ghcr.io",
        )

    def test_binary_image_save_streams_raw_bytes_without_utf8_decoding(self) -> None:
        env = dict(self.env, FAKE_BINARY_SAVE="1")
        result = subprocess.run(
            [sys.executable, str(DOCKER), "save", "alpine:latest"],
            env=env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"\x1f\x8b\x08\x00\xff\xfe")

    def test_boolean_equals_false_flags_are_not_inverted(self) -> None:
        prune_no_vol = self.docker("system", "prune", "--volumes=false", "--all=false")
        self.assertEqual(prune_no_vol.returncode, 0, prune_no_vol.stderr)
        self.assertNotIn("VOLUME prune", prune_no_vol.stdout)
        self.assertNotIn("IMAGE-PRUNE --all", prune_no_vol.stdout)

        prune_all = self.docker("system", "prune", "-a")
        self.assertEqual(prune_all.returncode, 0, prune_all.stderr)
        self.assertIn("IMAGE-PRUNE --all", prune_all.stdout)

        prune_bad = self.docker("system", "prune", "--volumes=maybe")
        self.assertEqual(prune_bad.returncode, 64)

        run_res = self.docker(
            "run",
            "-d",
            "--name=bool-false",
            "--rm=false",
            "--read-only=false",
            "alpine:latest",
            "sleep",
            "30",
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        last_run = [c for c in self.container_calls() if c and c[0] == "run"][-1]
        self.assertNotIn("--rm", last_run)
        self.assertNotIn("--read-only", last_run)

        logs_res = self.docker("logs", "--follow=false", "bool-false")
        self.assertEqual(logs_res.returncode, 0, logs_res.stderr)
        self.assertNotIn("--follow", logs_res.stdout)

    def test_cpu_shares_short_flag_is_refused_on_run_and_build(self) -> None:
        run_res = self.docker("run", "-c", "1024", "alpine:latest", "true")
        self.assertEqual(run_res.returncode, 64)
        self.assertIn("--cpu-shares", run_res.stderr)

        build_res = self.docker("build", "-c", "1024", ".")
        self.assertEqual(build_res.returncode, 64)
        self.assertIn("--cpu-shares", build_res.stderr)

    def test_parse_timestamp_handles_nanosecond_and_short_fractional_seconds(self) -> None:
        sys.path.insert(0, str(ROOT / "src"))
        from container_docker_shim.cli import _parse_timestamp

        ns = _parse_timestamp("2026-01-02T03:04:05.123456789Z")
        self.assertIsNotNone(ns)
        assert ns is not None
        self.assertEqual((ns.year, ns.month, ns.day, ns.microsecond), (2026, 1, 2, 123456))

        short = _parse_timestamp("2026-01-02T03:04:05.5Z")
        self.assertIsNotNone(short)
        assert short is not None
        self.assertEqual(short.microsecond, 500000)

        five = _parse_timestamp("2026-01-02T03:04:05.12345+02:00")
        self.assertIsNotNone(five)
        assert five is not None
        self.assertEqual(five.microsecond, 123450)

    def test_volume_named_and_bind_translation_and_validation(self) -> None:
        named = self.docker(
            "run",
            "-d",
            "--name",
            "vol-test",
            "-v",
            "mydata:/var/lib/data",
            "-v",
            "cachevol:/cache:ro",
            "-v",
            "./rel:/rel:rw",
            "-v",
            "../parent:/parent:rw,z",
            "-v",
            "~/home:/home:ro,delegated",
            "-v",
            "sub/dir:/sub",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(named.returncode, 0, named.stderr)
        last_run = [c for c in self.container_calls() if c and c[0] == "run"][-1]
        mounts = [
            last_run[idx + 1]
            for idx, tok in enumerate(last_run)
            if tok == "--mount"
        ]
        self.assertEqual(
            mounts,
            [
                "type=volume,source=mydata,target=/var/lib/data",
                "type=volume,source=cachevol,target=/cache,readonly",
                "type=bind,source=./rel,target=/rel",
                "type=bind,source=../parent,target=/parent",
                "type=bind,source=~/home,target=/home,readonly",
                "type=bind,source=sub/dir,target=/sub",
            ],
        )

        inspected = self.docker("inspect", "vol-test")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        [obj] = json.loads(inspected.stdout)
        self.assertEqual(obj["Mounts"][0]["Type"], "volume")
        self.assertEqual(obj["Mounts"][0]["Name"], "mydata")
        self.assertEqual(obj["Mounts"][0]["Driver"], "local")
        self.assertTrue(obj["Mounts"][0]["RW"])
        self.assertEqual(obj["Mounts"][1]["Type"], "volume")
        self.assertFalse(obj["Mounts"][1]["RW"])

        bad_volumes = (
            "/anonymous-only",
            ":/empty-source",
            "/empty-target:",
            "/host:/data:ro,rw",
            "/host:/data:rw:ro",
            "/a:b:/data",
            "/a:b:c:/data",
            "/host:/data:",
            "/host:reltarget",
            "/tmp/a=b:/data",
            "/host:/tmp/a=b",
            "/a,b:/data",
            "/host:/a,b",
            "vol,name:/data",
        )
        for spec in bad_volumes:
            with self.subTest(spec=spec):
                res = self.docker("run", "-d", "-v", spec, "alpine", "true")
                self.assertEqual(res.returncode, 64, res.stderr)

    def test_explicit_mount_safety_checks(self) -> None:
        ok = self.docker(
            "run",
            "-d",
            "--name",
            "mount-ok",
            "--mount",
            "type=volume,source=app_data,target=/data",
            "--mount",
            "type=bind,source=/host,target=/ro,readonly",
            "--mount",
            "type=bind,source=/host,target=/ro2,readonly=true",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)

        bad_mounts = (
            'type=bind,"source=/a,b",target=/data',
            "type=bind,source=/host,target=/data,readonly=false",
            "type=bind,source=/host,target=/data,readonly=0",
            "type=bind,source=/host,target=/data,readonly=f",
            "type=bind,source=/host,target=/data,ro=false",
            "type=bind,source=/host,target=/data,ro=0",
            "type=bind,source=/host,target=/data,ro=f",
            "type=bind,source=/host,target=/data,READONLY=FALSE",
            "type=bind,source=/host,target=/data,readonly=maybe",
            "type=bind,source=/host,target=/data,readonly=",
            "type=bind,source=/host,target=/data,ro=yes",
        )
        for spec in bad_mounts:
            with self.subTest(spec=spec):
                res = self.docker("run", "-d", "--mount", spec, "alpine", "true")
                self.assertEqual(res.returncode, 64, res.stderr)

    def test_memory_units_and_shm_size_normalization(self) -> None:
        res = self.docker(
            "run",
            "-d",
            "--name",
            "mem-norm",
            "--memory",
            "1.5g",
            "--shm-size",
            "64m",
            "alpine",
            "sleep",
            "infinity",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        last_run = [c for c in self.container_calls() if c and c[0] == "run"][-1]
        mem_idx = last_run.index("--memory")
        shm_idx = last_run.index("--shm-size")
        self.assertEqual(last_run[mem_idx + 1], "1536M")
        self.assertEqual(last_run[shm_idx + 1], "64M")

        cases = (
            ("512mb", "512M"),
            ("2GiB", "2G"),
            ("0.5GiB", "512M"),
            ("1.5g", "1536M"),
            ("2.0g", "2G"),
            ("0.5k", "512"),
            ("1024b", "1024"),
            ("1048576", "1048576"),
            (" 256mib ", "256M"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.clear_container_calls()
                r = self.docker(
                    "run", "--rm", "--memory", raw, "alpine", "true"
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                call = self.container_calls()[-1]
                self.assertEqual(call[call.index("--memory") + 1], expected)

        for bad in (
            "1.3k",
            "1.5b",
            "-512m",
            "512x",
            "",
            "abc",
            "1.0000000000000000000000000000001g",
            "\u0665\u0661\u0662m",
        ):
            with self.subTest(bad=bad):
                r = self.docker("run", "--rm", "--memory", bad, "alpine", "true")
                self.assertEqual(r.returncode, 64, r.stderr)

    def test_contradicted_boolean_flags_last_flag_wins(self) -> None:
        self.clear_container_calls()
        run_res = self.docker(
            "run",
            "-it",
            "--tty=false",
            "--rm",
            "--rm=false",
            "--init",
            "--init=false",
            "alpine",
            "true",
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        last_run = self.container_calls()[-1]
        self.assertIn("-i", last_run)
        self.assertNotIn("-t", last_run)
        self.assertNotIn("--rm", last_run)
        self.assertNotIn("--init", last_run)

        self.docker("run", "-d", "--name", "bool-exec", "alpine", "sleep", "infinity")
        self.clear_container_calls()
        exec_res = self.docker(
            "exec", "-i", "--interactive=false", "bool-exec", "cat", input_text="ignored\n"
        )
        self.assertEqual(exec_res.returncode, 0, exec_res.stderr)
        last_exec = self.container_calls()[-1]
        self.assertNotIn("-i", last_exec)
        self.assertEqual(exec_res.stdout.strip(), "EXEC cat")

        logs_res = self.docker("logs", "-f", "--follow=false", "--boot", "--boot=false", "bool-exec")
        self.assertEqual(logs_res.returncode, 0, logs_res.stderr)
        self.assertEqual(logs_res.stdout.strip(), "LOGS bool-exec")

        build_args_file = self.root / "build-bool-cancel.json"
        self.env["FAKE_CONTAINER_BUILD_ARGS"] = str(build_args_file)
        build_res = self.docker(
            "build", "--no-cache", "--no-cache=false", "-q", "--quiet=false", "."
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr)
        self.assertEqual(json.loads(build_args_file.read_text()), ["build", "."])

    def test_combined_short_flags_and_attached_values(self) -> None:
        # run: combined bools, attached value flags, and untouched container command flags
        run_res = self.docker(
            "run",
            "-dit",
            "-lrole=web",
            "-w/app",
            "-eFOO=bar",
            "-e=BAZ=qux",
            "-v/host:/data:ro",
            "-m512mb",
            "-u1000:1000",
            "-p8080:80",
            "--name",
            "short-run",
            "alpine",
            "ls",
            "-la",
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        last_run = [c for c in self.container_calls() if c and c[0] == "run"][-1]
        self.assertIn("-i", last_run)
        self.assertIn("-t", last_run)
        self.assertIn("FOO=bar", last_run)
        self.assertIn("BAZ=qux", last_run)
        self.assertIn("512M", last_run)
        self.assertEqual(last_run[-3:], ["alpine", "ls", "-la"])

        # run -c attached refused
        bad_run_c = self.docker("run", "-c1024", "alpine", "true")
        self.assertEqual(bad_run_c.returncode, 64)
        self.assertIn("--cpu-shares", bad_run_c.stderr)

        # unknown short cluster fails cleanly
        bad_run_cluster = self.docker("run", "-dz", "alpine", "true")
        self.assertEqual(bad_run_cluster.returncode, 64)

        # ps: -aq, -afstatus=running, -f=label=role=web
        ps_aq = self.docker("ps", "-aq")
        self.assertEqual(ps_aq.returncode, 0, ps_aq.stderr)
        self.assertIn("short-run", ps_aq.stdout.splitlines())

        ps_af = self.docker("ps", "-afstatus=running", "-f=label=role=web", "-q")
        self.assertEqual(ps_af.returncode, 0, ps_af.stderr)
        self.assertEqual(ps_af.stdout.strip(), "short-run")

        self.assertEqual(self.docker("ps", "-az").returncode, 64)

        # images: -qq
        img_qq = self.docker("images", "-qq")
        self.assertEqual(img_qq.returncode, 0, img_qq.stderr)
        self.assertEqual(img_qq.stdout.splitlines(), ["bbbbbbbbbbbb", "cccccccccccc"])
        self.assertEqual(self.docker("images", "-qz").returncode, 64)

        # build: -qt, -f, -m, -o, -c refused
        build_args_file = self.root / "build-short.json"
        self.env["FAKE_CONTAINER_BUILD_ARGS"] = str(build_args_file)
        build_res = self.docker(
            "build", "-qtmyimg:1", "-fDockerfile.short", "-m1.5g", "-otype=oci", "."
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr)
        self.assertEqual(
            json.loads(build_args_file.read_text()),
            [
                "build",
                "--quiet",
                "--tag",
                "myimg:1",
                "--file",
                "Dockerfile.short",
                "--memory",
                "1536M",
                "--output",
                "type=oci",
                ".",
            ],
        )
        self.assertEqual(self.docker("build", "-c512", ".").returncode, 64)

        # exec: -dit, attached -e/-u/-w, container command flags untouched
        self.clear_container_calls()
        exec_res = self.docker(
            "exec", "-du1000:1000", "-eK=V", "-w/tmp", "short-run", "sh", "-c", "ls -la"
        )
        self.assertEqual(exec_res.returncode, 0, exec_res.stderr)
        self.assertEqual(
            self.container_calls()[-1],
            [
                "exec",
                "--detach",
                "--user",
                "1000:1000",
                "-e",
                "K=V",
                "-w",
                "/tmp",
                "short-run",
                "sh",
                "-c",
                "ls -la",
            ],
        )

        # logs: -fn50, -fn=25, -fnall
        self.assertEqual(
            self.docker("logs", "-fn50", "short-run").stdout.strip(),
            "LOGS --follow -n 50 short-run",
        )
        self.assertEqual(
            self.docker("logs", "-fn=25", "short-run").stdout.strip(),
            "LOGS --follow -n 25 short-run",
        )
        self.assertEqual(
            self.docker("logs", "-fnall", "short-run").stdout.strip(),
            "LOGS --follow short-run",
        )

        # stop: -t10, -sTERM
        self.clear_container_calls()
        stop_res = self.docker("stop", "-t10", "-sTERM", "short-run")
        self.assertEqual(stop_res.returncode, 0, stop_res.stderr)
        self.assertEqual(
            self.container_calls()[-1],
            ["stop", "--time", "10", "--signal", "TERM", "short-run"],
        )

        # start: -ia
        self.clear_container_calls()
        start_res = self.docker("start", "-ia", "short-run")
        self.assertEqual(start_res.returncode, 0, start_res.stderr)
        self.assertEqual(
            self.container_calls()[-1],
            ["start", "--attach", "--interactive", "short-run"],
        )

        # restart: -t5
        self.clear_container_calls()
        restart_res = self.docker("restart", "-t5", "short-run")
        self.assertEqual(restart_res.returncode, 0, restart_res.stderr)
        self.assertIn(["stop", "--time", "5", "short-run"], self.container_calls())

        # export: -o/tmp/a.tar
        export_res = self.docker("export", "-o/tmp/a.tar", "short-run")
        self.assertEqual(export_res.returncode, 0, export_res.stderr)
        self.assertEqual(export_res.stdout.strip(), "EXPORT -o /tmp/a.tar short-run")

        # login: -ume and refused -psecret
        login_res = self.docker("login", "-ume", "ghcr.io")
        self.assertEqual(login_res.returncode, 0, login_res.stderr)
        self.assertEqual(
            login_res.stdout.strip(), "REGISTRY login --username me ghcr.io"
        )
        self.assertEqual(self.docker("login", "-psecret", "ghcr.io").returncode, 64)

        # system prune: -af / -fa
        prune_res = self.docker("system", "prune", "-af")
        self.assertEqual(prune_res.returncode, 0, prune_res.stderr)
        self.assertIn("IMAGE-PRUNE --all", prune_res.stdout)
        self.assertEqual(self.docker("system", "prune", "-az").returncode, 64)

        # rm: -ff
        self.clear_container_calls()
        rm_res = self.docker("rm", "-ff", "short-run")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertEqual(self.container_calls()[-1], ["rm", "--force", "short-run"])
        self.assertEqual(self.docker("rm", "-fx", "short-run").returncode, 64)

    def test_commit_and_container_commit(self) -> None:
        res = self.docker("commit", "myctr", "myrepo/myimg:v1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "COMMIT myctr myrepo/myimg:v1")

        alias = self.docker("container", "commit", "myctr", "myrepo/myimg:v2")
        self.assertEqual(alias.returncode, 0, alias.stderr)
        self.assertEqual(alias.stdout.strip(), "COMMIT myctr myrepo/myimg:v2")

        ddash = self.docker("commit", "--", "myctr", "myrepo/myimg:v3")
        self.assertEqual(ddash.returncode, 0, ddash.stderr)
        self.assertEqual(ddash.stdout.strip(), "COMMIT myctr myrepo/myimg:v3")

        refused_cases = (
            ("-a", "Alice", "myctr", "img:1"),
            ("--author=Alice", "myctr", "img:1"),
            ("-c", "CMD /bin/sh", "myctr", "img:1"),
            ("--change=ENV A=1", "myctr", "img:1"),
            ("-m", "snapshot", "myctr", "img:1"),
            ("-msnapshot", "myctr", "img:1"),
            ("--message=snapshot", "myctr", "img:1"),
            ("-p", "myctr", "img:1"),
            ("--pause=false", "myctr", "img:1"),
            ("--no-pause", "myctr", "img:1"),
            ("-pmmsg", "myctr", "img:1"),
        )
        for args in refused_cases:
            with self.subTest(args=args):
                r = self.docker("commit", *args)
                self.assertEqual(r.returncode, 64)
                self.assertIn(
                    "unsupported docker commit option for Apple container",
                    r.stderr,
                )

        for bad_pos in ((), ("myctr",), ("myctr", "img:1", "extra")):
            with self.subTest(bad_pos=bad_pos):
                r = self.docker("commit", *bad_pos)
                self.assertEqual(r.returncode, 64)
                self.assertIn("commit requires CONTAINER and REPOSITORY[:TAG]", r.stderr)

    def test_passthrough_forwards_sigterm_and_normalizes_exit_code(self) -> None:
        for mode, expected_rc in (("default", 143), ("trap", 42)):
            with self.subTest(mode=mode):
                ready_file = self.root / f"ready-{mode}"
                sig_fake = self.root / f"sig-container-{mode}"
                sig_fake.write_text(
                    f"#!{sys.executable}\n"
                    + textwrap.dedent(
                        f"""\
                        import os, signal, sys, time
                        from pathlib import Path
                        if {mode!r} == "trap":
                            def handler(signum, frame):
                                sys.exit(42)
                            signal.signal(signal.SIGTERM, handler)
                        else:
                            signal.signal(signal.SIGTERM, signal.SIG_DFL)
                        Path({str(ready_file)!r}).write_text(str(os.getpid()))
                        time.sleep(30)
                        """
                    )
                )
                sig_fake.chmod(0o755)
                env = dict(self.env, CONTAINER_DOCKER_SHIM_CONTAINER=str(sig_fake))
                proc = subprocess.Popen(
                    [sys.executable, str(DOCKER), "logs", "-f", "sig-ctr"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    deadline = time.monotonic() + 5.0
                    while not ready_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(
                        ready_file.exists(), "child did not reach ready state"
                    )
                    proc.send_signal(signal.SIGTERM)
                    _out, err = proc.communicate(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                self.assertEqual(proc.returncode, expected_rc, err)

    def test_passthrough_sigint_single_delivery_on_pty_and_forwarded_non_tty(self) -> None:
        # 1. Controlling PTY: Ctrl-C delivers SIGINT via kernel to process group;
        #    shim must NOT re-send a second SIGINT to the child.
        pty_ready = self.root / "pty-ready"
        pty_log = self.root / "pty-sigint.log"
        pty_fake = self.root / "pty-sigint-container"
        pty_fake.write_text(
            f"#!{sys.executable}\n"
            + textwrap.dedent(
                f"""\
                import signal, sys, time
                from pathlib import Path
                log = Path({str(pty_log)!r})
                got_first = False
                def handler(signum, frame):
                    global got_first
                    with log.open("a") as fh:
                        fh.write("SIGINT\\n")
                    got_first = True
                signal.signal(signal.SIGINT, handler)
                Path({str(pty_ready)!r}).write_text("ready")
                deadline = time.monotonic() + 5.0
                while not got_first and time.monotonic() < deadline:
                    time.sleep(0.02)
                # Stay alive briefly so any spurious second SIGINT is observed.
                time.sleep(0.25)
                sys.exit(130 if got_first else 1)
                """
            )
        )
        pty_fake.chmod(0o755)
        pty_env = dict(self.env, CONTAINER_DOCKER_SHIM_CONTAINER=str(pty_fake))
        master_fd, slave_fd = pty.openpty()

        def _attach_ctty() -> None:
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            with subprocess.Popen(
                [sys.executable, str(DOCKER), "logs", "-f", "pty-ctr"],
                env=pty_env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=subprocess.PIPE,
                preexec_fn=_attach_ctty,
                close_fds=True,
                text=True,
            ) as proc:
                os.close(slave_fd)
                slave_fd = -1
                try:
                    deadline = time.monotonic() + 5.0
                    while not pty_ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(pty_ready.exists(), "pty child did not start")
                    os.write(master_fd, b"\x03")
                    assert proc.stderr is not None
                    err = proc.stderr.read()
                    rc = proc.wait(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            self.assertEqual(rc, 130, err)
            self.assertEqual(pty_log.read_text().splitlines(), ["SIGINT"])
        finally:
            if slave_fd != -1:
                os.close(slave_fd)
            os.close(master_fd)

        # 2. Non-TTY: shim forwards SIGINT to child.
        notty_ready = self.root / "notty-ready"
        notty_log = self.root / "notty-sigint.log"
        notty_fake = self.root / "notty-sigint-container"
        notty_fake.write_text(
            f"#!{sys.executable}\n"
            + textwrap.dedent(
                f"""\
                import signal, sys, time
                from pathlib import Path
                log = Path({str(notty_log)!r})
                def handler(signum, frame):
                    with log.open("a") as fh:
                        fh.write("SIGINT\\n")
                    sys.exit(130)
                signal.signal(signal.SIGINT, handler)
                Path({str(notty_ready)!r}).write_text("ready")
                time.sleep(30)
                """
            )
        )
        notty_fake.chmod(0o755)
        notty_env = dict(self.env, CONTAINER_DOCKER_SHIM_CONTAINER=str(notty_fake))
        with subprocess.Popen(
            [sys.executable, str(DOCKER), "logs", "-f", "notty-ctr"],
            env=notty_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                deadline = time.monotonic() + 5.0
                while not notty_ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(notty_ready.exists(), "non-tty child did not start")
                proc.send_signal(signal.SIGINT)
                _out, err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertEqual(proc.returncode, 130, err)
            self.assertEqual(notty_log.read_text().splitlines(), ["SIGINT"])

    def test_oserror_on_unexecutable_container_binary_is_clean(self) -> None:
        bad_bin = self.root / "not-executable"
        bad_bin.write_text("#!/bin/sh\necho hi\n")
        bad_bin.chmod(0o644)
        self.env["CONTAINER_DOCKER_SHIM_CONTAINER"] = str(bad_bin)

        for cmd in (("ps",), ("logs", "ctr1")):
            with self.subTest(cmd=cmd):
                res = self.docker(*cmd)
                self.assertEqual(res.returncode, 1)
                self.assertIn("failed to run Apple container CLI", res.stderr)
                self.assertNotIn("Traceback", res.stderr)

    def test_broken_pipe_small_output_exits_141_cleanly(self) -> None:
        r_fd, w_fd = os.pipe()
        os.close(r_fd)
        try:
            with subprocess.Popen(
                [sys.executable, str(DOCKER), "--help"],
                env=self.env,
                stdout=w_fd,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                os.close(w_fd)
                w_fd = -1
                assert proc.stderr is not None
                err = proc.stderr.read()
                rc = proc.wait(timeout=5)
        finally:
            if w_fd != -1:
                os.close(w_fd)
        self.assertEqual(rc, 141, err)
        self.assertEqual(err, "")

    def test_broken_pipe_exits_141_cleanly(self) -> None:
        # Generate enough rows so writing stdout reliably hits EPIPE after pipe closes.
        state = {
            "containers": {
                f"ctr-{idx:04d}": {
                    "id": f"ctr-{idx:04d}",
                    "configuration": {
                        "id": f"ctr-{idx:04d}",
                        "labels": {},
                        "image": {
                            "reference": "alpine:latest",
                            "descriptor": {"digest": "sha256:" + "a" * 64},
                        },
                        "initProcess": {"executable": "sleep", "arguments": ["1"]},
                        "mounts": [],
                        "publishedPorts": [],
                        "resources": {"cpus": 1, "memoryInBytes": 1024},
                        "creationDate": "2026-01-01T00:00:00Z",
                    },
                    "status": {
                        "state": "running",
                        "startedDate": "2026-01-01T00:00:05Z",
                        "networks": [],
                    },
                }
                for idx in range(3000)
            }
        }
        Path(self.env["FAKE_CONTAINER_STATE"]).write_text(json.dumps(state))
        with subprocess.Popen(
            [sys.executable, str(DOCKER), "ps"],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            assert proc.stdout is not None
            assert proc.stderr is not None
            first_line = proc.stdout.readline()
            self.assertTrue(first_line)
            proc.stdout.close()
            err = proc.stderr.read()
            rc = proc.wait(timeout=5)
        self.assertEqual(rc, 141, err)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
