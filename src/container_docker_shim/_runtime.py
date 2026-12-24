"""Shared runtime, option, normalization, and schema helpers for the shim."""

from __future__ import annotations

import fractions
import json
import os
import platform as host_platform
import re
import shutil
import signal
import subprocess
import sys
import threading
from typing import Any


DOCKER_ZERO_TIME = "0001-01-01T00:00:00Z"
SUPPORTED_CONTAINER_VERSION = "1.8.0"

_MEMORY_RE = re.compile(r"^(\d+(?:\.\d+)?)([a-zA-Z]*)$", re.ASCII)
_MEMORY_SUFFIX_INDEX: dict[str, int] = {
    "": 0,
    "b": 0,
    "k": 1,
    "kb": 1,
    "kib": 1,
    "m": 2,
    "mb": 2,
    "mib": 2,
    "g": 3,
    "gb": 3,
    "gib": 3,
    "t": 4,
    "tb": 4,
    "tib": 4,
    "p": 5,
    "pb": 5,
    "pib": 5,
}
_MEMORY_UNITS = ("", "K", "M", "G", "T", "P")


class ShimError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def _container_bin() -> str:
    override = os.environ.get("CONTAINER_DOCKER_SHIM_CONTAINER")
    if override:
        return override
    return shutil.which("container") or "container"


def _debug(message: str) -> None:
    if os.environ.get("CONTAINER_DOCKER_SHIM_DEBUG"):
        print(f"docker-for-apple-container debug: {message}", file=sys.stderr)


def _normalize_returncode(code: int) -> int:
    if code < 0:
        return 128 + (-code)
    return code


def _run_container_capture(
    args: list[str], *, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = [_container_bin(), *args]
    _debug("container capture: " + json.dumps(cmd))
    try:
        return subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise ShimError(f"Apple container CLI not found: {_container_bin()}")
    except OSError as exc:
        raise ShimError(
            f"failed to run Apple container CLI ({_container_bin()}): {exc}"
        )


def _is_foreground_tty() -> bool:
    try:
        pgrp = os.getpgrp()
    except OSError:
        return False
    for fd in (0, 1, 2):
        try:
            if os.isatty(fd) and os.tcgetpgrp(fd) == pgrp:
                return True
        except OSError:
            continue
    return False


def _run_container_passthrough(args: list[str], *, stdin: Any = None) -> int:
    cmd = [_container_bin(), *args]
    _debug("container passthrough: " + json.dumps(cmd))
    stdin_stream = sys.stdin if stdin is None else stdin

    proc: subprocess.Popen[Any] | None = None
    pending_signals: list[int] = []
    previous_handlers: dict[int, Any] = {}
    foreground_tty = _is_foreground_tty()

    def _deliver_signal(signum: int) -> None:
        if signum == signal.SIGINT and foreground_tty:
            return
        if proc is None:
            pending_signals.append(signum)
            return
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    def _handle_signal(signum: int, _frame: Any) -> None:
        _deliver_signal(signum)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            prev = signal.getsignal(sig)
            if prev not in (signal.SIG_IGN, None):
                previous_handlers[sig] = prev
                signal.signal(sig, _handle_signal)

    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=stdin_stream,
                stdout=sys.stdout,
                stderr=sys.stderr,
            )
        except FileNotFoundError:
            raise ShimError(f"Apple container CLI not found: {_container_bin()}")
        except OSError as exc:
            raise ShimError(
                f"failed to run Apple container CLI ({_container_bin()}): {exc}"
            )

        while pending_signals:
            sig = pending_signals.pop(0)
            if proc.poll() is None:
                try:
                    proc.send_signal(sig)
                except OSError:
                    pass

        try:
            while True:
                try:
                    rc = proc.wait()
                    break
                except KeyboardInterrupt:
                    _deliver_signal(signal.SIGINT)
        except OSError as exc:
            raise ShimError(
                f"failed to wait on Apple container CLI ({_container_bin()}): {exc}"
            )
    finally:
        for sig, prev in previous_handlers.items():
            signal.signal(sig, prev)

    return _normalize_returncode(rc)


def _print_completed(result: subprocess.CompletedProcess[str]) -> None:
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)


def _die(message: str, code: int = 1) -> int:
    print(f"docker-for-apple-container: {message}", file=sys.stderr)
    return code


def _take_value(argv: list[str], index: int, opt: str) -> tuple[str, int]:
    arg = argv[index]
    if arg.startswith("--") and "=" in arg:
        return arg.split("=", 1)[1], index + 1
    if (
        len(arg) > 2
        and arg[0] == "-"
        and not arg.startswith("--")
        and arg[:2] in ("-e", "-v", "-w", "-u", "-m", "-p", "-f", "-t", "-c", "-o")
    ):
        return arg[2:], index + 1
    if index + 1 >= len(argv):
        raise ShimError(f"{opt} requires a value", 64)
    return argv[index + 1], index + 2


def _consume_value(
    argv: list[str], index: int, opt: str, inline_value: str | None
) -> tuple[str, int]:
    if inline_value is not None:
        return inline_value, index + 1
    return _take_value(argv, index, opt)


def _parse_bool_flag(opt: str, inline_value: str | None) -> bool:
    if inline_value is None:
        return True
    lowered = inline_value.lower()
    if lowered in ("1", "t", "true"):
        return True
    if lowered in ("0", "f", "false"):
        return False
    raise ShimError(f"invalid boolean value for {opt}: {inline_value}", 64)


def _split_long(arg: str) -> tuple[str, str | None]:
    if arg.startswith("--") and "=" in arg:
        key, value = arg.split("=", 1)
        return key, value
    return arg, None


def _split_short_cluster(
    token: str, *, bool_flags: str = "", value_flags: str = ""
) -> list[str] | None:
    if len(token) <= 2 or token[0] != "-" or token[1] == "-":
        return None
    expanded: list[str] = []
    for idx, ch in enumerate(token[1:]):
        if ch in bool_flags:
            expanded.append(f"-{ch}")
        elif ch in value_flags:
            expanded.append(f"-{ch}")
            if idx + 2 < len(token):
                rest = token[idx + 2:]
                if rest.startswith("="):
                    rest = rest[1:]
                expanded.append(rest)
            return expanded
        else:
            return None
    return expanded


def _normalize_memory(value: str) -> str:
    raw = value.strip()
    match = _MEMORY_RE.fullmatch(raw)
    if not match:
        raise ShimError(f"unsupported memory value: {value}", 64)
    number_str, unit_raw = match.groups()
    unit_idx = _MEMORY_SUFFIX_INDEX.get(unit_raw.lower())
    if unit_idx is None:
        raise ShimError(f"unsupported memory unit in value: {value}", 64)
    try:
        amount = fractions.Fraction(number_str)
    except ValueError:
        raise ShimError(f"unsupported memory value: {value}", 64)

    while amount.denominator != 1 and unit_idx > 0:
        amount *= 1024
        unit_idx -= 1

    if amount.denominator != 1:
        raise ShimError(f"unsupported fractional memory value: {value}", 64)
    return f"{amount.numerator}{_MEMORY_UNITS[unit_idx]}"


def _normalize_cpus(value: str) -> str:
    try:
        parsed = float(value)
    except ValueError:
        return value
    if parsed.is_integer():
        return str(int(parsed))
    return value


def _is_host_path(source: str) -> bool:
    return source.startswith((".", "/", "~")) or "/" in source


def _translate_volume(value: str) -> list[str]:
    parts = value.split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise ShimError(f"unsupported volume syntax: {value}", 64)
    source = parts[0]
    target = parts[1]
    if not source or not target:
        raise ShimError(f"unsupported volume syntax: {value}", 64)
    if not target.startswith("/"):
        raise ShimError(
            f"volume mount target must be an absolute path: {value}",
            64,
        )
    if "," in source or "," in target:
        raise ShimError(
            f"Apple container --mount does not support commas in mount path: {value}",
            64,
        )
    if "=" in source or "=" in target:
        raise ShimError(
            f"Apple container --mount does not support '=' in mount path: {value}",
            64,
        )

    modes: list[str] = []
    if len(parts) == 3:
        mode_raw = parts[2]
        if not mode_raw.strip():
            raise ShimError(f"unsupported volume syntax: {value}", 64)
        modes = [item.strip() for item in mode_raw.split(",") if item.strip()]
        if not modes:
            raise ShimError(f"unsupported volume syntax: {value}", 64)

    mode_set = set(modes)
    if "ro" in mode_set and "rw" in mode_set:
        raise ShimError(
            f"conflicting volume mount modes in {value}: both ro and rw specified",
            64,
        )
    readonly = "ro" in mode_set
    ignored = [item for item in modes if item not in ("ro", "rw")]
    if ignored:
        _debug(
            f"ignoring unsupported Docker volume options for {source}:{target}: "
            + ",".join(ignored)
        )

    mount_type = "bind" if _is_host_path(source) else "volume"
    mount = f"type={mount_type},source={source},target={target}"
    if readonly:
        mount += ",readonly"
    return ["--mount", mount]


def _validate_mount_spec(value: str) -> str:
    if '"' in value:
        raise ShimError(
            "Apple container --mount does not support CSV-quoted mount specs",
            64,
        )
    for token in value.split(","):
        part = token.strip()
        if "=" in part:
            key, val = part.split("=", 1)
            if key.strip().lower() in ("readonly", "ro"):
                lowered = val.strip().lower()
                if lowered in ("false", "0", "f"):
                    raise ShimError(
                        f"Apple container --mount does not support {part}; "
                        "omit readonly for read-write mounts",
                        64,
                    )
                if lowered not in ("true", "1", "t"):
                    raise ShimError(
                        f"invalid boolean value in --mount option: {part}",
                        64,
                    )
    return value


def _tmpfs_path(value: str) -> str:
    if ":" not in value:
        return value
    path, options = value.split(":", 1)
    _debug(f"discarding Docker tmpfs options for {path}: {options}")
    return path


def _deep_get(item: Any, *path: str) -> Any:
    cur = item
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _labels_from_item(item: dict[str, Any]) -> dict[str, str]:
    raw = _deep_get(item, "configuration", "labels") or {}
    return {str(k): str(v) for k, v in raw.items()}


def _docker_state(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("running", "created", "paused", "restarting", "dead"):
        return raw
    if raw in ("stopped", "exited", "terminated"):
        return "exited"
    if not raw:
        return "unknown"
    return raw


def _without_cidr(value: Any) -> str:
    return str(value or "").split("/", 1)[0]


def _normalize_networks(item: dict[str, Any]) -> list[dict[str, str]]:
    raw = _deep_get(item, "status", "networks") or []
    if not isinstance(raw, list):
        return []

    networks: list[dict[str, str]] = []
    for attachment in raw:
        if not isinstance(attachment, dict):
            continue
        name = str(attachment.get("network") or "")
        if not name:
            continue
        networks.append(
            {
                "name": name,
                "ipv4": _without_cidr(attachment.get("ipv4Address")),
                "gateway": str(attachment.get("ipv4Gateway") or ""),
                "ipv6": _without_cidr(attachment.get("ipv6Address")),
                "mac": str(attachment.get("macAddress") or ""),
            }
        )
    return networks


def _normalize_process(item: dict[str, Any]) -> dict[str, Any]:
    process = _deep_get(item, "configuration", "initProcess") or {}
    if not isinstance(process, dict):
        process = {}
    user = process.get("user") or {}
    rendered_user = ""
    if isinstance(user, dict):
        user_id = user.get("id") or {}
        raw = user.get("raw") or {}
        if isinstance(user_id, dict) and (
            "uid" in user_id or "gid" in user_id
        ):
            rendered_user = f"{user_id.get('uid', 0)}:{user_id.get('gid', 0)}"
        elif isinstance(raw, dict):
            rendered_user = str(raw.get("userString") or "")
    arguments = process.get("arguments") or []
    environment = process.get("environment") or []
    return {
        "path": str(process.get("executable") or ""),
        "args": [str(value) for value in arguments]
        if isinstance(arguments, list)
        else [],
        "env": [str(value) for value in environment]
        if isinstance(environment, list)
        else [],
        "working_dir": str(process.get("workingDirectory") or ""),
        "tty": bool(process.get("terminal")),
        "user": rendered_user,
    }


def _mount_type(raw: Any) -> tuple[str, str]:
    if not isinstance(raw, dict) or not raw:
        return "bind", ""
    name = next(iter(raw))
    payload = raw.get(name) or {}
    if name == "volume":
        volume_name = payload.get("name") if isinstance(payload, dict) else ""
        return "volume", str(volume_name or "")
    if name == "tmpfs":
        return "tmpfs", ""
    return "bind", ""


def _normalize_mounts(item: dict[str, Any]) -> list[dict[str, Any]]:
    mounts = _deep_get(item, "configuration", "mounts") or []
    if not isinstance(mounts, list):
        return []
    normalized: list[dict[str, Any]] = []
    for mount in mounts:
        if not isinstance(mount, dict):
            continue
        options = mount.get("options") or []
        if not isinstance(options, list):
            options = []
        mount_type, name = _mount_type(mount.get("type"))
        normalized.append(
            {
                "Type": mount_type,
                "Name": name,
                "Source": str(mount.get("source") or ""),
                "Destination": str(mount.get("destination") or ""),
                "Driver": "local" if mount_type == "volume" else "",
                "Mode": ",".join(str(option) for option in options),
                "RW": "ro" not in options,
                "Propagation": "",
            }
        )
    return normalized


def _normalize_published_ports(
    item: dict[str, Any],
) -> dict[str, list[dict[str, str]]]:
    ports = _deep_get(item, "configuration", "publishedPorts") or []
    if not isinstance(ports, list):
        return {}
    normalized: dict[str, list[dict[str, str]]] = {}
    for port in ports:
        if not isinstance(port, dict):
            continue
        raw_host_port = port.get("hostPort")
        raw_container_port = port.get("containerPort")
        if raw_host_port is None or raw_container_port is None:
            continue
        try:
            host_port = int(raw_host_port)
            container_port = int(raw_container_port)
            count = int(port.get("count") or 1)
        except (TypeError, ValueError):
            continue
        protocol = str(port.get("proto") or "tcp").lower()
        host_ip = str(port.get("hostAddress") or "0.0.0.0")
        for offset in range(max(0, count)):
            key = f"{container_port + offset}/{protocol}"
            normalized.setdefault(key, []).append(
                {
                    "HostIp": host_ip,
                    "HostPort": str(host_port + offset),
                }
            )
    return normalized


def _normalize_resources(item: dict[str, Any]) -> dict[str, int]:
    resources = _deep_get(item, "configuration", "resources") or {}
    if not isinstance(resources, dict):
        resources = {}
    try:
        cpus = int(resources.get("cpus") or 0)
    except (TypeError, ValueError):
        cpus = 0
    try:
        memory = int(resources.get("memoryInBytes") or 0)
    except (TypeError, ValueError):
        memory = 0
    return {"cpus": cpus, "memory": memory}


def _normalize_list_item(item: dict[str, Any]) -> dict[str, Any]:
    """Translate the supported runtime's container JSON without schema guessing."""
    item_id = item.get("id")
    image = _deep_get(item, "configuration", "image", "reference")
    raw_state = _deep_get(item, "status", "state")
    if not (
        isinstance(item_id, str)
        and item_id
        and isinstance(image, str)
        and image
        and isinstance(raw_state, str)
        and raw_state
        and isinstance(_deep_get(item, "configuration", "labels"), dict)
    ):
        raise ShimError(
            f"unexpected container JSON; expected Apple container {SUPPORTED_CONTAINER_VERSION} "
            "id, configuration.image.reference, configuration.labels, and status.state"
        )
    name = item_id

    labels = _labels_from_item(item)

    docker_state = _docker_state(raw_state)
    created_at = str(
        _deep_get(item, "configuration", "creationDate") or DOCKER_ZERO_TIME
    )
    started_at = str(
        _deep_get(item, "status", "startedDate") or DOCKER_ZERO_TIME
    )
    # Apple does not expose a stop timestamp. Preserve the existing Docker
    # presentation's last-known-time approximation for exited containers.
    if docker_state == "exited":
        finished_at = str(
            (started_at if started_at != DOCKER_ZERO_TIME else None)
            or (created_at if created_at != DOCKER_ZERO_TIME else None)
            or DOCKER_ZERO_TIME
        )
    else:
        finished_at = DOCKER_ZERO_TIME
    configuration = item["configuration"]
    process = _normalize_process(item)
    resources = _normalize_resources(item)
    mounts = _normalize_mounts(item)
    networks = _normalize_networks(item)
    ports = _normalize_published_ports(item)
    dns = configuration.get("dns") or {}
    if not isinstance(dns, dict):
        dns = {}

    return {
        "id": str(item_id or name),
        "apple_id": str(item_id or name),
        "name": str(name or item_id),
        "image": image,
        "image_id": str(
            _deep_get(item, "configuration", "image", "descriptor", "digest")
            or ""
        ),
        "state": docker_state,
        "labels": labels,
        "created_at": created_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "networks": networks,
        "ports": ports,
        "mounts": mounts,
        "path": process["path"],
        "args": process["args"],
        "env": process["env"],
        "working_dir": process["working_dir"],
        "tty": process["tty"],
        "user": process["user"],
        "cpus": resources["cpus"],
        "memory": resources["memory"],
        "read_only": bool(configuration.get("readOnly")),
        "shm_size": int(configuration.get("shmSize") or 0),
        "init": bool(configuration.get("useInit")),
        "cap_add": [str(value) for value in configuration.get("capAdd") or []],
        "cap_drop": [str(value) for value in configuration.get("capDrop") or []],
        "dns": [str(value) for value in dns.get("nameservers") or []],
        "dns_search": [str(value) for value in dns.get("searchDomains") or []],
        "dns_options": [str(value) for value in dns.get("options") or []],
        "platform": configuration.get("platform") or {},
    }


def _inspect_container_item(ident: str) -> dict[str, Any] | None:
    result = _run_container_capture(["inspect", ident])
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    item = data[0] if isinstance(data, list) and len(data) == 1 else None
    return item if isinstance(item, dict) else None


def _load_container_rows(
    all_containers: bool,
) -> tuple[int, list[dict[str, Any]], str]:
    args = ["list"]
    if all_containers:
        args.append("--all")
    args.extend(["--format", "json"])
    result = _run_container_capture(args)
    if result.returncode != 0:
        return result.returncode, [], result.stderr or result.stdout
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError as exc:
        return 1, [], f"could not parse container list JSON: {exc}"
    if not isinstance(data, list):
        return (
            1,
            [],
            f"expected Apple container {SUPPORTED_CONTAINER_VERSION} list JSON array",
        )

    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            return 1, [], "expected a container object in list JSON"
        row = _normalize_list_item(item)
        rows.append(row)
    return 0, rows, ""


def _platform_tuple(value: str) -> tuple[str, str, str]:
    parts = value.split("/")
    if len(parts) not in (2, 3) or not all(parts):
        raise ShimError(
            f"invalid platform {value!r}; expected os/arch[/variant]", 64
        )
    return parts[0], parts[1], parts[2] if len(parts) == 3 else ""


def _host_image_platform() -> tuple[str, str, str]:
    machine = host_platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    return "linux", arch, ""


def _require_image_dict(
    value: Any, field: str, *, allow_none: bool = False
) -> dict[str, Any]:
    if value is None and allow_none:
        return {}
    if not isinstance(value, dict):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} object for {field}"
        )
    return value


def _require_image_size(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} non-negative integer for {field}"
        )
    return value


def _validate_image_configuration(
    item: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    configuration = _require_image_dict(item.get("configuration"), "configuration")
    descriptor = _require_image_dict(
        configuration.get("descriptor"), "configuration.descriptor"
    )
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not digest:
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} non-empty string for "
            "configuration.descriptor.digest"
        )
    name = configuration.get("name")
    if not isinstance(name, str):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} string for configuration.name"
        )
    creation_date = configuration.get("creationDate")
    if creation_date is not None and not isinstance(creation_date, str):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} string for configuration.creationDate"
        )
    _require_image_size(descriptor.get("size"), "configuration.descriptor.size")
    return configuration, descriptor


def _select_image_variant(
    item: dict[str, Any], requested_platform: str | None
) -> dict[str, Any]:
    raw_variants = item.get("variants")
    if not isinstance(raw_variants, list) or any(
        not isinstance(variant, dict) for variant in raw_variants
    ):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} list of objects for variants"
        )
    variants: list[dict[str, Any]] = raw_variants
    for variant in variants:
        platform = _require_image_dict(
            variant.get("platform"), "variants[].platform", allow_none=True
        )
        for key in ("os", "architecture", "variant"):
            val = platform.get(key)
            if val is not None and not isinstance(val, str):
                raise ShimError(
                    f"unexpected image JSON; expected Apple container "
                    f"{SUPPORTED_CONTAINER_VERSION} string for "
                    f"variants[].platform.{key}"
                )

    wanted = (
        _platform_tuple(requested_platform)
        if requested_platform is not None
        else _host_image_platform()
    )
    if not variants:
        if requested_platform is not None:
            raise ShimError(
                f"image has no platform matching {requested_platform}", 1
            )
        return {}

    for variant in variants:
        platform = variant.get("platform") or {}
        candidate = (
            str(platform.get("os") or ""),
            str(platform.get("architecture") or ""),
            str(platform.get("variant") or ""),
        )
        if candidate[:2] == wanted[:2] and (
            not wanted[2] or candidate[2] == wanted[2]
        ):
            return variant
    if requested_platform is not None:
        raise ShimError(f"image has no platform matching {requested_platform}", 1)
    return variants[0]
