from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
import re
import subprocess
import sys
import uuid
from typing import Any

from ._runtime import (
    DOCKER_ZERO_TIME,
    SUPPORTED_CONTAINER_VERSION,
    ShimError,
    _consume_value,
    _debug,
    _die,
    _inspect_container_item,
    _load_container_rows,
    _normalize_cpus,
    _normalize_list_item,
    _normalize_memory,
    _normalize_returncode,
    _parse_bool_flag,
    _print_completed,
    _require_image_dict,
    _require_image_size,
    _run_container_capture,
    _run_container_passthrough,
    _select_image_variant,
    _split_long,
    _split_short_cluster,
    _take_value,
    _tmpfs_path,
    _translate_volume,
    _validate_image_configuration,
    _validate_mount_spec,
)


def _unsupported(command: str) -> int:
    return _die(
        f"unsupported Docker command: {command}. "
        "This shim translates the Docker commands with a clean Apple container "
        "equivalent; stateful or unmapped commands are intentionally not implemented.",
        64,
    )


def _is_go_template(value: str) -> bool:
    """Docker --format takes Go templates; Apple container takes an enum."""
    return "{{" in (value or "")


@dataclass
class _CompiledPsFilters:
    labels: list[tuple[str, str | None]]
    ids: list[str]
    names: list[re.Pattern[str]]
    statuses: list[str]
    ancestors: list[str]
    networks: list[str]
    volumes: list[str]


def _compile_ps_filters(filters: list[str]) -> _CompiledPsFilters:
    labels: list[tuple[str, str | None]] = []
    ids: list[str] = []
    names: list[re.Pattern[str]] = []
    statuses: list[str] = []
    ancestors: list[str] = []
    networks: list[str] = []
    volumes: list[str] = []

    for filt in filters:
        if "=" not in filt:
            raise ShimError(f"unsupported docker ps filter: {filt}", 64)
        key, value = filt.split("=", 1)
        if key == "label":
            if "=" in value:
                lk, lv = value.split("=", 1)
                labels.append((lk, lv))
            else:
                labels.append((value, None))
        elif key == "id":
            ids.append(value)
        elif key == "name":
            try:
                names.append(re.compile(value))
            except re.error as exc:
                raise ShimError(
                    f"invalid docker ps name filter regex {value!r}: {exc}", 64
                )
        elif key == "status":
            wanted = value.strip().lower()
            if wanted == "stopped":
                wanted = "exited"
            statuses.append(wanted)
        elif key == "ancestor":
            ancestors.append(value)
        elif key == "network":
            networks.append(value)
        elif key == "volume":
            volumes.append(value)
        else:
            raise ShimError(f"unsupported docker ps filter: {filt}", 64)

    return _CompiledPsFilters(
        labels=labels,
        ids=ids,
        names=names,
        statuses=statuses,
        ancestors=ancestors,
        networks=networks,
        volumes=volumes,
    )


_HEX_ID_RE = re.compile(r"[0-9a-f]+", re.ASCII)


def _matches_image_id_prefix(short_image_id: str, wanted: str) -> bool:
    if not short_image_id:
        return False
    if wanted.startswith("sha256:"):
        suffix = wanted[7:]
        return (
            bool(suffix)
            and _HEX_ID_RE.fullmatch(suffix) is not None
            and short_image_id.startswith(suffix)
        )
    return (
        len(wanted) >= 12
        and _HEX_ID_RE.fullmatch(wanted) is not None
        and short_image_id.startswith(wanted)
    )


def _matches_filter(
    row: dict[str, Any], compiled: _CompiledPsFilters
) -> bool:
    labels: dict[str, str] = row.get("labels") or {}
    for key, expected in compiled.labels:
        if expected is None:
            if key not in labels:
                return False
        elif labels.get(key) != expected:
            return False

    if compiled.statuses and row.get("state") not in compiled.statuses:
        return False

    if compiled.names:
        name = row.get("name", "")
        if not any(
            pattern.search(name) is not None
            or pattern.search("/" + name) is not None
            for pattern in compiled.names
        ):
            return False

    if compiled.ids:
        row_id = row.get("id", "")
        if not any(row_id.startswith(wanted) for wanted in compiled.ids):
            return False

    if compiled.ancestors:
        image = row.get("image", "")
        image_id = row.get("image_id", "")
        short_image_id = image_id.removeprefix("sha256:")
        repository, tag = _split_image_reference(image) if image else ("", "")
        candidates = (
            {image, repository, f"{repository}:{tag}"} if image else set()
        )
        if not any(
            wanted in candidates
            or _matches_image_id_prefix(short_image_id, wanted)
            for wanted in compiled.ancestors
        ):
            return False

    if compiled.networks:
        attachments = row.get("networks") or []
        if not any(
            attachment.get("name") == wanted
            or attachment.get("name", "").startswith(wanted)
            for wanted in compiled.networks
            for attachment in attachments
        ):
            return False

    if compiled.volumes:
        mounts = row.get("mounts") or []
        if not any(
            bool(wanted)
            and wanted
            in (
                mount.get("Name", ""),
                mount.get("Source", ""),
                mount.get("Destination", ""),
            )
            for wanted in compiled.volumes
            for mount in mounts
        ):
            return False

    return True


def _format_port_bindings(ports: dict[str, list[dict[str, str]]]) -> str:
    rendered: list[str] = []
    for container_port, bindings in ports.items():
        if not bindings:
            rendered.append(container_port)
            continue
        for binding in bindings:
            host_ip = binding.get("HostIp", "")
            host_port = binding.get("HostPort", "")
            prefix = f"{host_ip}:" if host_ip else ""
            rendered.append(f"{prefix}{host_port}->{container_port}")
    return ", ".join(rendered)


def _docker_ps_object(row: dict[str, Any]) -> dict[str, Any]:
    command = " ".join([row.get("path", ""), *(row.get("args") or [])]).strip()
    labels = row.get("labels") or {}
    mounts = row.get("mounts") or []
    networks = row.get("networks") or []
    started = row.get("started_at") or row.get("created_at")
    return {
        "ID": row.get("id", ""),
        "Image": row.get("image", ""),
        "Command": json.dumps(command) if command else "",
        "CreatedAt": row.get("created_at", DOCKER_ZERO_TIME),
        "RunningFor": _human_age(started),
        "Ports": _format_port_bindings(row.get("ports") or {}),
        "State": row.get("state", ""),
        "Status": row.get("state", ""),
        "Names": row.get("name", ""),
        "Name": row.get("name", ""),
        "Labels": ",".join(f"{key}={value}" for key, value in sorted(labels.items())),
        "Mounts": ",".join(
            mount.get("Name") or mount.get("Source") or "" for mount in mounts
        ),
        "Networks": ",".join(network.get("name", "") for network in networks),
    }


def _split_image_reference(reference: str) -> tuple[str, str]:
    without_digest = reference.split("@", 1)[0]
    last_slash = without_digest.rfind("/")
    last_colon = without_digest.rfind(":")
    if last_colon > last_slash:
        return without_digest[:last_colon], without_digest[last_colon + 1:]
    return without_digest, "latest"


_FRAC_SECONDS_RE = re.compile(r"\.(\d+)")


def _parse_timestamp(value: Any) -> datetime.datetime | None:
    raw = str(value or "").strip()
    if not raw or raw == DOCKER_ZERO_TIME:
        return None
    normalized = raw.replace("Z", "+00:00")
    # Python 3.9/3.10 fromisoformat() only accepts 0, 3, or 6 fractional digits.
    normalized = _FRAC_SECONDS_RE.sub(
        lambda match: "." + match.group(1)[:6].ljust(6, "0"),
        normalized,
        count=1,
    )
    try:
        parsed = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _human_age(value: Any) -> str:
    parsed = _parse_timestamp(value)
    if parsed is None:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc)
    seconds = max(0, int((now - parsed).total_seconds()))
    units = (
        (365 * 24 * 60 * 60, "year"),
        (30 * 24 * 60 * 60, "month"),
        (24 * 60 * 60, "day"),
        (60 * 60, "hour"),
        (60, "minute"),
    )
    for length, name in units:
        if seconds >= length:
            count = seconds // length
            suffix = "" if count == 1 else "s"
            return f"{count} {name}{suffix} ago"
    return f"{seconds} second{'s' if seconds != 1 else ''} ago"


def _human_size(value: Any) -> str:
    try:
        size = max(0, int(value or 0))
    except (TypeError, ValueError):
        size = 0
    units = ("B", "kB", "MB", "GB", "TB", "PB")
    amount = float(size)
    unit = units[0]
    for unit in units:
        if amount < 1000 or unit == units[-1]:
            break
        amount /= 1000
    if unit == "B":
        return f"{int(amount)}B"
    rendered = f"{amount:.1f}".rstrip("0").rstrip(".")
    return f"{rendered}{unit}"


def _require_image_optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} string for {field}"
        )
    return value


def _require_image_optional_str_list(
    value: Any, field: str
) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} list of strings for {field}"
        )
    return value


def _require_image_optional_str_dict(
    value: Any, field: str
) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or any(
        not isinstance(k, str) or not isinstance(v, str)
        for k, v in value.items()
    ):
        raise ShimError(
            f"unexpected image JSON; expected Apple container "
            f"{SUPPORTED_CONTAINER_VERSION} string map for {field}"
        )
    return value


def _docker_image_object(
    item: dict[str, Any], requested_platform: str | None
) -> dict[str, Any]:
    configuration, descriptor = _validate_image_configuration(item)
    variant = _select_image_variant(item, requested_platform)
    variant_size = _require_image_size(variant.get("size"), "variants[].size")
    platform = _require_image_dict(
        variant.get("platform"), "variants[].platform", allow_none=True
    )
    variant_config = _require_image_dict(
        variant.get("config"), "variants[].config", allow_none=True
    )
    config = _require_image_dict(
        variant_config.get("config"),
        "variants[].config.config",
        allow_none=True,
    )
    rootfs = _require_image_dict(
        variant_config.get("rootfs"),
        "variants[].config.rootfs",
        allow_none=True,
    )

    variant_created = _require_image_optional_str(
        variant_config.get("created"), "variants[].config.created"
    )
    variant_arch = _require_image_optional_str(
        variant_config.get("architecture"), "variants[].config.architecture"
    )
    variant_os = _require_image_optional_str(
        variant_config.get("os"), "variants[].config.os"
    )
    entrypoint = _require_image_optional_str_list(
        config.get("Entrypoint"), "variants[].config.config.Entrypoint"
    )
    cmd = _require_image_optional_str_list(
        config.get("Cmd"), "variants[].config.config.Cmd"
    )
    env = _require_image_optional_str_list(
        config.get("Env"), "variants[].config.config.Env"
    )
    working_dir = _require_image_optional_str(
        config.get("WorkingDir"), "variants[].config.config.WorkingDir"
    )
    user = _require_image_optional_str(
        config.get("User"), "variants[].config.config.User"
    )
    labels = _require_image_optional_str_dict(
        config.get("Labels"), "variants[].config.config.Labels"
    )
    rootfs_type = _require_image_optional_str(
        rootfs.get("type"), "variants[].config.rootfs.type"
    )
    diff_ids = _require_image_optional_str_list(
        rootfs.get("diff_ids"), "variants[].config.rootfs.diff_ids"
    )

    reference: str = configuration["name"]
    repository, _tag = _split_image_reference(reference) if reference else ("", "")
    digest: str = descriptor["digest"]
    created = str(
        variant_created
        or configuration.get("creationDate")
        or DOCKER_ZERO_TIME
    )
    descriptor_size = descriptor.get("size")
    size = (
        variant_size
        if variant_size is not None
        else (descriptor_size if descriptor_size is not None else 0)
    )
    repo_tags = [reference] if reference and "@" not in reference else []
    repo_digests = [f"{repository}@{digest}"] if repository and digest else []

    return {
        "Id": digest,
        "RepoTags": repo_tags,
        "RepoDigests": repo_digests,
        "Created": created,
        "Size": size,
        "VirtualSize": size,
        "Architecture": str(
            platform.get("architecture") or variant_arch or ""
        ),
        "Os": str(platform.get("os") or variant_os or ""),
        "Variant": str(platform.get("variant") or ""),
        "Config": {
            "Entrypoint": entrypoint,
            "Cmd": cmd,
            "Env": env,
            "WorkingDir": working_dir or "",
            "User": user or "",
            "Labels": labels,
        },
        "RootFS": {
            "Type": rootfs_type or "layers",
            "Layers": diff_ids or [],
        },
    }


def _docker_image_list_row(
    item: dict[str, Any], *, no_trunc: bool
) -> dict[str, Any]:
    configuration, descriptor = _validate_image_configuration(item)
    reference: str = configuration["name"]
    repository, tag = (
        _split_image_reference(reference) if reference else ("<none>", "<none>")
    )
    digest: str = descriptor["digest"]
    image_id = digest if no_trunc else digest.removeprefix("sha256:")[:12]
    created = str(configuration.get("creationDate") or DOCKER_ZERO_TIME)
    size = int(descriptor.get("size") or 0)
    return {
        "ID": image_id,
        "Repository": repository,
        "Tag": tag,
        "Digest": digest,
        "CreatedSince": _human_age(created),
        "CreatedAt": created,
        "Size": _human_size(size),
    }


def _docker_inspect_object(row: dict[str, Any]) -> dict[str, Any]:
    state = row.get("state") or "unknown"
    running = state == "running"
    attachments = row.get("networks") or []
    networks = {
        attachment["name"]: {
            "IPAddress": attachment.get("ipv4", ""),
            "Gateway": attachment.get("gateway", ""),
            "GlobalIPv6Address": attachment.get("ipv6", ""),
            "MacAddress": attachment.get("mac", ""),
        }
        for attachment in attachments
    }
    return {
        "Id": row.get("id", ""),
        "Name": row.get("name", ""),
        "Image": row.get("image_id") or row.get("image", ""),
        "Created": row.get("created_at", DOCKER_ZERO_TIME),
        "Path": row.get("path", ""),
        "Args": row.get("args", []),
        "Platform": _container_platform_os(row.get("platform")),
        "Config": {
            "Image": row.get("image", ""),
            "Labels": row.get("labels", {}),
            "Env": row.get("env", []),
            "WorkingDir": row.get("working_dir", ""),
            "User": row.get("user", ""),
            "Tty": bool(row.get("tty")),
            "Cmd": None,
            "Entrypoint": None,
        },
        "HostConfig": {
            "Memory": row.get("memory", 0),
            "NanoCpus": row.get("cpus", 0) * 1_000_000_000,
            "ReadonlyRootfs": bool(row.get("read_only")),
            "ShmSize": row.get("shm_size", 0),
            "CapAdd": row.get("cap_add", []),
            "CapDrop": row.get("cap_drop", []),
            "Init": bool(row.get("init")),
            "Dns": row.get("dns", []),
            "DnsSearch": row.get("dns_search", []),
            "DnsOptions": row.get("dns_options", []),
        },
        "State": {
            "Status": state,
            "Running": running,
            "StartedAt": row.get("started_at", DOCKER_ZERO_TIME),
            "FinishedAt": (
                DOCKER_ZERO_TIME
                if running
                else row.get("finished_at", DOCKER_ZERO_TIME)
            ),
        },
        "NetworkSettings": {
            "IPAddress": attachments[0].get("ipv4", "") if attachments else "",
            "Ports": row.get("ports", {}),
            "Networks": networks,
        },
        "Mounts": row.get("mounts", []),
    }


def _container_platform_os(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("os") or "")
    return str(value or "")


_INSPECT_PATH_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _compile_template(
    template: str, *, subject: str
) -> list[tuple[str, Any, bool]]:
    tokens: list[tuple[str, Any, bool]] = []
    cursor = 0
    while cursor < len(template):
        start = template.find("{{", cursor)
        stray_close = template.find("}}", cursor)
        if stray_close != -1 and (start == -1 or stray_close < start):
            raise ShimError(f"malformed {subject} format: unmatched '}}'", 64)
        if start == -1:
            tokens.append(("literal", template[cursor:], False))
            break
        if start > cursor:
            tokens.append(("literal", template[cursor:start], False))

        end = template.find("}}", start + 2)
        if end == -1:
            raise ShimError(f"malformed {subject} format: unmatched '{{'", 64)
        expression = template[start + 2:end].strip()
        if not expression or "{{" in expression:
            raise ShimError(
                f"unsupported {subject} format expression: {expression!r}", 64
            )

        parts = expression.split()
        use_json = False
        if len(parts) == 1:
            path = parts[0]
        elif len(parts) == 2 and parts[0] == "json":
            use_json = True
            path = parts[1]
        else:
            raise ShimError(
                f"unsupported {subject} format expression: {expression}", 64
            )

        if path == ".":
            segments: tuple[str, ...] = ()
        elif path.startswith("."):
            segments = tuple(path[1:].split("."))
            if not segments or any(
                not _INSPECT_PATH_SEGMENT.fullmatch(segment) for segment in segments
            ):
                raise ShimError(f"unsupported {subject} field path: {path}", 64)
        else:
            raise ShimError(
                f"unsupported {subject} format expression: {expression}", 64
            )

        tokens.append((path, segments, use_json))
        cursor = end + 2
    return tokens


def _template_field_value(
    obj: dict[str, Any], path: str, segments: tuple[str, ...], *, subject: str
) -> Any:
    value: Any = obj
    for segment in segments:
        if not isinstance(value, dict) or segment not in value:
            raise ShimError(f"unsupported {subject} field: {path}", 64)
        value = value[segment]
    return value


def _render_template(
    tokens: list[tuple[str, Any, bool]],
    obj: dict[str, Any],
    *,
    subject: str,
) -> str:
    rendered: list[str] = []
    for token, payload, use_json in tokens:
        if token == "literal":
            rendered.append(str(payload))
            continue

        path = token
        value = _template_field_value(obj, path, payload, subject=subject)
        if use_json:
            rendered.append(
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            )
        elif isinstance(value, bool):
            rendered.append("true" if value else "false")
        elif value is None:
            rendered.append("")
        elif isinstance(value, (dict, list)):
            raise ShimError(
                f"{subject} field {path} is a composite value; "
                f"use '{{{{json {path}}}}}'",
                64,
            )
        else:
            rendered.append(str(value))
    return "".join(rendered)


def cmd_version(argv: list[str]) -> int:
    if argv:
        return _unsupported("version " + " ".join(argv))
    cli = _run_container_capture(["--version"])
    if cli.returncode != 0:
        _print_completed(cli)
        return cli.returncode
    status = _run_container_capture(["system", "status"])
    if status.returncode != 0:
        sys.stderr.write(status.stderr or status.stdout)
        if not (status.stderr or status.stdout):
            sys.stderr.write("Apple container service is unavailable. Run: container system start\n")
        return status.returncode
    version = (cli.stdout or "").strip()
    print("Client:")
    print(f" Version: {version}")
    print("Server:")
    print(" Engine: Apple container")
    return 0


def cmd_info(argv: list[str]) -> int:
    fmt = None
    i = 0
    while i < len(argv):
        arg, value = _split_long(argv[i])
        if arg == "--format":
            fmt = value
            if fmt is None:
                fmt, i = _take_value(argv, i, "--format")
                continue
        else:
            return _unsupported("info " + " ".join(argv))
        i += 1

    status = _run_container_capture(["system", "status"])
    if status.returncode != 0:
        sys.stderr.write(status.stderr or status.stdout)
        return status.returncode

    if fmt:
        if fmt == "{{.Driver}}":
            print("apple-container")
            return 0
        return _die(f"unsupported docker info format: {fmt}", 64)
    print("Storage Driver: apple-container")
    print("Container Runtime: Apple container")
    return 0


def cmd_image(argv: list[str]) -> int:
    if not argv:
        return _unsupported("image")
    sub = argv[0]
    if sub == "inspect":
        return cmd_image_inspect(argv[1:])
    if sub in ("ls", "list"):
        return cmd_image_list(argv[1:])
    if sub in ("pull", "rm", "tag", "push", "save", "load", "prune"):
        return _run_container_passthrough(["image", sub, *argv[1:]])
    return _unsupported("image " + sub)


def cmd_image_inspect(argv: list[str]) -> int:
    fmt: str | None = None
    requested_platform: str | None = None
    images: list[str] = []
    i = 0
    while i < len(argv):
        raw = argv[i]
        arg, value = _split_long(raw)
        if raw == "-f":
            fmt, i = _take_value(argv, i, "-f")
            continue
        if raw.startswith("-f") and not raw.startswith("--"):
            fmt = raw[2:]
            if fmt.startswith("="):
                fmt = fmt[1:]
        elif arg == "--format":
            fmt = value
            if fmt is None:
                fmt, i = _take_value(argv, i, "--format")
                continue
        elif arg == "--platform":
            requested_platform = value
            if requested_platform is None:
                requested_platform, i = _take_value(argv, i, "--platform")
                continue
        elif raw.startswith("-"):
            return _die(f"unsupported image inspect option: {raw}", 64)
        else:
            images.append(raw)
        i += 1
    if not images:
        return _die("image inspect requires an image", 64)
    template = None
    if fmt is not None and fmt != "json":
        template = _compile_template(fmt, subject="image inspect")

    result = _run_container_capture(["image", "inspect", *images])
    if result.returncode != 0:
        _print_completed(result)
        return result.returncode
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError as exc:
        return _die(f"could not parse image inspect JSON: {exc}")
    if not isinstance(data, list):
        return _die(f"expected Apple container {SUPPORTED_CONTAINER_VERSION} image inspect JSON array")
    if any(not isinstance(item, dict) for item in data):
        return _die("expected an image object in image inspect JSON")
    objects = [
        _docker_image_object(item, requested_platform)
        for item in data
    ]

    if fmt == "json":
        for obj in objects:
            print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        return 0
    if template is not None:
        output = [
            _render_template(template, obj, subject="image inspect")
            for obj in objects
        ]
        for line in output:
            print(line)
        return 0
    print(json.dumps(objects, indent=2))
    return 0


def cmd_image_list(argv: list[str]) -> int:
    fmt: str | None = None
    quiet = False
    no_trunc = False
    show_digests = False
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        raw = tokens[i]
        expanded = _split_short_cluster(raw, bool_flags="q")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(raw)
        if arg in ("-q", "--quiet"):
            quiet = _parse_bool_flag(arg, value)
        elif arg == "--no-trunc":
            no_trunc = _parse_bool_flag(arg, value)
        elif arg == "--digests":
            show_digests = _parse_bool_flag(arg, value)
        elif arg == "--format":
            fmt, i = _consume_value(tokens, i, "--format", value)
            continue
        elif raw.startswith("-"):
            return _die(f"unsupported image list option: {raw}", 64)
        else:
            return _die(f"image list repository filters are unsupported: {raw}", 64)
        i += 1

    template = None
    if not quiet and fmt is not None and fmt != "json":
        if fmt.startswith("table"):
            return _die("image list table templates are not supported", 64)
        template = _compile_template(fmt, subject="image list")

    result = _run_container_capture(["image", "list", "--format", "json"])
    if result.returncode != 0:
        _print_completed(result)
        return result.returncode
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError as exc:
        return _die(f"could not parse image list JSON: {exc}")
    if not isinstance(data, list):
        return _die(f"expected Apple container {SUPPORTED_CONTAINER_VERSION} image list JSON array")
    if any(not isinstance(item, dict) for item in data):
        return _die("expected an image object in image list JSON")
    rows = [
        _docker_image_list_row(item, no_trunc=no_trunc)
        for item in data
    ]

    if quiet:
        for row in rows:
            print(row["ID"])
        return 0
    if fmt == "json":
        for row in rows:
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
        return 0
    if template is not None:
        output = [
            _render_template(template, row, subject="image list") for row in rows
        ]
        for line in output:
            print(line)
        return 0

    headers = ["REPOSITORY", "TAG"]
    if show_digests:
        headers.append("DIGEST")
    headers.extend(["IMAGE ID", "CREATED", "SIZE"])
    print("\t".join(headers))
    for row in rows:
        values = [row["Repository"], row["Tag"]]
        if show_digests:
            values.append(row["Digest"])
        values.extend([row["ID"], row["CreatedSince"], row["Size"]])
        print("\t".join(values))
    return 0


def cmd_ps(argv: list[str]) -> int:
    all_containers = False
    quiet = False
    filters: list[str] = []
    fmt: str | None = None

    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        expanded = _split_short_cluster(current, bool_flags="aq", value_flags="f")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-a", "--all"):
            all_containers = _parse_bool_flag(arg, value)
        elif arg in ("-q", "--quiet"):
            quiet = _parse_bool_flag(arg, value)
        elif arg == "--no-trunc":
            _parse_bool_flag(arg, value)
        elif arg in ("--filter", "-f"):
            filt_value, i = _consume_value(tokens, i, arg, value)
            filters.append(filt_value)
            continue
        elif arg == "--format":
            fmt, i = _consume_value(tokens, i, arg, value)
            continue
        else:
            return _die(f"unsupported ps option: {current}", 64)
        i += 1

    compiled_filters = _compile_ps_filters(filters)
    template = None
    if not quiet and fmt is not None and fmt != "json":
        if fmt.startswith("table"):
            return _die("docker ps table templates are not supported", 64)
        template = _compile_template(fmt, subject="ps")

    code, rows, err = _load_container_rows(all_containers)
    if code != 0:
        sys.stderr.write(err)
        return code
    rows = [row for row in rows if _matches_filter(row, compiled_filters)]
    if quiet:
        for row in rows:
            print(row["id"])
        return 0
    objects = [_docker_ps_object(row) for row in rows]
    if fmt == "json":
        for obj in objects:
            print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        return 0
    if template is not None:
        output = [_render_template(template, obj, subject="ps") for obj in objects]
        for line in output:
            print(line)
        return 0
    print("CONTAINER ID\tIMAGE\tCOMMAND\tCREATED\tSTATUS\tPORTS\tNAMES")
    for obj in objects:
        print(
            "\t".join(
                str(obj[key])
                for key in (
                    "ID",
                    "Image",
                    "Command",
                    "RunningFor",
                    "Status",
                    "Ports",
                    "Names",
                )
            )
        )
    return 0


def cmd_inspect(argv: list[str]) -> int:
    fmt: str | None = None
    inspect_type: str | None = None
    ids: list[str] = []
    i = 0
    while i < len(argv):
        raw = argv[i]
        arg, value = _split_long(raw)
        if raw == "-f":
            fmt, i = _take_value(argv, i, "-f")
            continue
        if raw.startswith("-f") and not raw.startswith("--"):
            fmt = raw[2:]
            if fmt.startswith("="):
                fmt = fmt[1:]
        elif arg == "--format":
            fmt = value
            if fmt is None:
                fmt, i = _take_value(argv, i, "--format")
                continue
        elif arg == "--type":
            inspect_type = value
            if inspect_type is None:
                inspect_type, i = _take_value(argv, i, "--type")
                continue
        elif raw.startswith("-"):
            return _die(f"unsupported inspect option: {raw}", 64)
        else:
            ids.append(raw)
        i += 1

    if inspect_type not in (None, "container"):
        return _die(
            f"unsupported inspect type: {inspect_type}. Only container is supported",
            64,
        )
    if not ids:
        return _die("inspect requires at least one container", 64)
    template = (
        _compile_template(fmt, subject="inspect")
        if fmt is not None and fmt != "json"
        else None
    )

    objects: list[dict[str, Any]] = []
    for ident in ids:
        result = _run_container_capture(["inspect", ident])
        if result.returncode != 0:
            _print_completed(result)
            return result.returncode
        try:
            data = json.loads(result.stdout or "[]")
        except ValueError as exc:
            return _die(f"could not parse inspect JSON for {ident}: {exc}")
        item = data[0] if isinstance(data, list) and len(data) == 1 else None
        if not isinstance(item, dict):
            return _die(f"expected Apple container {SUPPORTED_CONTAINER_VERSION} inspect JSON array for {ident}")
        row = _normalize_list_item(item)
        objects.append(_docker_inspect_object(row))

    if fmt == "json":
        for obj in objects:
            print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        return 0

    if template is not None:
        output = [
            _render_template(template, obj, subject="inspect") for obj in objects
        ]
        for line in output:
            print(line)
        return 0

    print(json.dumps(objects, indent=2))
    return 0


def cmd_container(argv: list[str]) -> int:
    if not argv:
        return _die("container requires a subcommand", 64)
    if argv[0] == "inspect":
        return cmd_inspect(argv[1:])
    if argv[0] == "port":
        return cmd_port(argv[1:])
    if argv[0] == "prune":
        return cmd_container_prune(argv[1:])
    if argv[0] == "commit":
        return cmd_commit(argv[1:])
    return _unsupported("container " + " ".join(argv))


def _host_binding(binding: dict[str, str]) -> str:
    host_ip = binding.get("HostIp", "")
    host_port = binding.get("HostPort", "")
    if ":" in host_ip and not host_ip.startswith("["):
        host_ip = f"[{host_ip}]"
    return f"{host_ip}:{host_port}" if host_ip else host_port


def cmd_port(argv: list[str]) -> int:
    if not argv or len(argv) > 2 or argv[0].startswith("-"):
        return _die("port requires CONTAINER [PRIVATE_PORT[/PROTO]]", 64)
    ident = argv[0]
    private_port = argv[1] if len(argv) == 2 else None
    if private_port is not None and "/" not in private_port:
        private_port += "/tcp"
    item = _inspect_container_item(ident)
    if item is None:
        return _die(f"could not inspect container: {ident}", 1)
    row = _normalize_list_item(item)
    ports = row.get("ports") or {}
    if private_port is not None:
        bindings = ports.get(private_port) or []
        if not bindings:
            return _die(f"container has no published port {private_port}", 1)
        for binding in bindings:
            print(_host_binding(binding))
        return 0
    for container_port, bindings in ports.items():
        for binding in bindings:
            print(f"{container_port} -> {_host_binding(binding)}")
    return 0


def _record_bool_opt(
    opts: list[str],
    bool_state: dict[str, bool],
    bool_slots: dict[str, int],
    flag: str,
    enabled: bool,
) -> None:
    bool_state[flag] = enabled
    if flag not in bool_slots:
        bool_slots[flag] = len(opts)
        opts.append(flag)


def _finalize_bool_opts(
    opts: list[str],
    bool_state: dict[str, bool],
    bool_slots: dict[str, int],
) -> list[str]:
    slot_indices = {idx: flag for flag, idx in bool_slots.items()}
    return [
        tok
        for idx, tok in enumerate(opts)
        if idx not in slot_indices or bool_state[slot_indices[idx]]
    ]


def _parse_run_options(
    argv: list[str],
) -> tuple[list[str], str, list[str], bool, str | None]:
    """Translate Docker `run`/`create` flags into Apple container flags.

    Returns (opts, image, command, detach, name). `opts` never contains `-d`;
    the caller decides whether to detach. Raises ShimError on unsupported input
    so main() renders the standard clear error.
    """
    value_options = {
        "--arch",
        "--cap-add",
        "--cap-drop",
        "--cidfile",
        "--dns",
        "--dns-option",
        "--dns-search",
        "--entrypoint",
        "--env-file",
        "--platform",
        "--publish",
        "--runtime",
        "--ulimit",
    }
    bool_options = {"--init", "--read-only", "--rm", "--no-dns"}
    # Common Docker run flags Apple `container run` has no equivalent for. Refuse
    # them with a clear message instead of forwarding a flag the CLI rejects opaquely.
    unsupported_apple_options = {"--add-host", "--hostname"}

    detach = False
    name = None
    opts: list[str] = []
    bool_state: dict[str, bool] = {}
    bool_slots: dict[str, int] = {}
    image = None
    command: list[str] = []

    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current == "--":
            if i + 1 >= len(tokens):
                raise ShimError("run requires an image", 64)
            image = tokens[i + 1]
            command = tokens[i + 2:]
            break
        if not current.startswith("-"):
            image = current
            command = tokens[i + 1:]
            break

        expanded = _split_short_cluster(
            current, bool_flags="dit", value_flags="lwevmupc"
        )
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue

        arg, inline_value = _split_long(current)

        if arg in ("-d", "--detach"):
            detach = _parse_bool_flag(arg, inline_value)
        elif arg in ("-i", "--interactive"):
            _record_bool_opt(
                opts,
                bool_state,
                bool_slots,
                "-i",
                _parse_bool_flag(arg, inline_value),
            )
        elif arg in ("-t", "--tty"):
            _record_bool_opt(
                opts,
                bool_state,
                bool_slots,
                "-t",
                _parse_bool_flag(arg, inline_value),
            )
        elif arg == "--name":
            value, i = _consume_value(tokens, i, "--name", inline_value)
            name = value
            opts.extend(["--name", value])
            continue
        elif arg in ("--label", "-l"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--label", value])
            continue
        elif arg in ("--workdir", "--cwd", "-w"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["-w", value])
            continue
        elif arg in ("--env", "-e"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["-e", value])
            continue
        elif arg in ("--volume", "-v"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(_translate_volume(value))
            continue
        elif arg == "--mount":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--mount", _validate_mount_spec(value)])
            continue
        elif arg == "--tmpfs":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--tmpfs", _tmpfs_path(value)])
            continue
        elif arg in ("--memory", "-m"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--memory", _normalize_memory(value)])
            continue
        elif arg == "--shm-size":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--shm-size", _normalize_memory(value)])
            continue
        elif arg == "--cpus":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--cpus", _normalize_cpus(value)])
            continue
        elif arg in ("-c", "--cpu-shares"):
            raise ShimError(
                "unsupported docker run option for Apple container: "
                "-c/--cpu-shares (use --cpus for vCPU count)",
                64,
            )
        elif arg in ("--user", "-u"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--user", value])
            continue
        elif arg == "--network":
            value, i = _consume_value(tokens, i, arg, inline_value)
            if value == "none":
                raise ShimError(
                    "Docker --network=none has no verified Apple container equivalent; refusing unsafe translation",
                    64,
                )
            opts.extend(["--network", value])
            continue
        elif arg in ("--security-opt", "--pids-limit", "--storage-opt"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            _debug(f"accepted no-op run option {arg}={value}")
            continue
        elif arg in unsupported_apple_options:
            raise ShimError(
                f"unsupported docker run option for Apple container: {current}",
                64,
            )
        elif arg in value_options or arg == "-p":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend([arg, value])
            continue
        elif arg in bool_options:
            _record_bool_opt(
                opts,
                bool_state,
                bool_slots,
                arg,
                _parse_bool_flag(arg, inline_value),
            )
        else:
            raise ShimError(f"unsupported docker run option: {current}", 64)
        i += 1

    if image is None:
        raise ShimError("run requires an image", 64)
    return _finalize_bool_opts(opts, bool_state, bool_slots), image, command, detach, name


def _print_new_container_id(
    result: subprocess.CompletedProcess[str], fallback: str | None
) -> int:
    """Print the container ID from a run -d / create, Docker-style (one ID line)."""
    if result.returncode != 0:
        _print_completed(result)
        return result.returncode
    stdout_lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    container_id = stdout_lines[-1] if stdout_lines else (fallback or "")
    if any(ch.isspace() for ch in container_id):
        container_id = fallback or container_id
    print(container_id)
    return 0


def cmd_run(argv: list[str]) -> int:
    opts, image, command, detach, name = _parse_run_options(argv)
    if not detach:
        return _run_container_passthrough(["run", *opts, image, *command])
    if name is None:
        name = "docker-shim-" + uuid.uuid4().hex[:12]
        opts = ["--name", name, *opts]
    result = _run_container_capture(["run", "-d", *opts, image, *command])
    return _print_new_container_id(result, name)


def cmd_build(argv: list[str]) -> int:
    opts: list[str] = []
    bool_state: dict[str, bool] = {}
    bool_slots: dict[str, int] = {}
    context = "."
    saw_context = False

    value_options = {
        "--arch",
        "--build-arg",
        "--file",
        "--label",
        "--output",
        "--platform",
        "--progress",
        "--secret",
        "--target",
    }
    bool_options = {"--no-cache", "--pull", "--quiet"}

    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current in ("-h", "--help"):
            return _run_container_passthrough(["build", "--help"])
        if current == "--":
            if i + 1 < len(tokens):
                if saw_context:
                    return _die("build accepts only one context directory", 64)
                context = tokens[i + 1]
                saw_context = True
                if i + 2 < len(tokens):
                    return _die("build accepts only one context directory", 64)
            break
        if not current.startswith("-"):
            if saw_context:
                return _die("build accepts only one context directory", 64)
            context = current
            saw_context = True
            i += 1
            continue

        expanded = _split_short_cluster(
            current, bool_flags="q", value_flags="tfmoc"
        )
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue

        arg, inline_value = _split_long(current)
        if arg in ("--tag", "-t"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--tag", value])
            continue
        if arg in ("--file", "-f"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--file", value])
            continue
        if arg in ("--memory", "-m"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--memory", _normalize_memory(value)])
            continue
        if arg == "--cpus":
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--cpus", _normalize_cpus(value)])
            continue
        if arg in ("-c", "--cpu-shares"):
            return _die(
                "unsupported docker build option for Apple container: "
                "-c/--cpu-shares (use --cpus for vCPU count)",
                64,
            )
        if arg in ("--output", "-o"):
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend(["--output", value])
            continue
        if arg in value_options:
            value, i = _consume_value(tokens, i, arg, inline_value)
            opts.extend([arg, value])
            continue
        if arg in bool_options or arg == "-q":
            flag = "--quiet" if arg == "-q" else arg
            _record_bool_opt(
                opts,
                bool_state,
                bool_slots,
                flag,
                _parse_bool_flag(arg, inline_value),
            )
        elif arg in {"--rm", "--force-rm"}:
            _parse_bool_flag(arg, inline_value)
            _debug(f"accepted no-op build option {arg}")
        elif arg in {
            "--add-host",
            "--build-context",
            "--cache-from",
            "--cache-to",
            "--iidfile",
            "--load",
            "--network",
            "--push",
            "--ssh",
            "--ulimit",
        }:
            return _die(f"unsupported docker build option for Apple container: {current}", 64)
        else:
            return _die(f"unsupported docker build option: {current}", 64)
        i += 1

    final_opts = _finalize_bool_opts(opts, bool_state, bool_slots)
    return _run_container_passthrough(["build", *final_opts, context])


def _refresh_compose_hosts_after_start(idents: list[str], operation: str) -> None:
    if not idents:
        return
    try:
        # Lazy import avoids loading compose machinery on non-compose commands.
        from .compose import refresh_hosts_for_started_containers

        refresh_hosts_for_started_containers(idents)
    except ShimError as exc:
        print(
            f"docker-for-apple-container: {operation} completed, but compose "
            f"service discovery refresh failed: {exc}",
            file=sys.stderr,
        )


def cmd_start(argv: list[str]) -> int:
    attach = False
    interactive = False
    ids: list[str] = []
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        raw = tokens[i]
        if raw == "--":
            ids.extend(tokens[i + 1:])
            break
        expanded = _split_short_cluster(raw, bool_flags="ai")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(raw)
        if arg in ("-a", "--attach"):
            attach = _parse_bool_flag(arg, value)
        elif arg in ("-i", "--interactive"):
            interactive = _parse_bool_flag(arg, value)
        elif raw.startswith("-"):
            return _die(f"unsupported start option: {raw}", 64)
        else:
            ids.append(raw)
        i += 1
    if not ids:
        return _die("start requires at least one container", 64)
    if (attach or interactive) and len(ids) != 1:
        return _die("start attach/interactive supports exactly one container", 64)
    if attach or interactive:
        args = ["start"]
        if attach:
            args.append("--attach")
        if interactive:
            args.append("--interactive")
        args.append(ids[0])
        return _run_container_passthrough(args)

    rc = 0
    started: list[str] = []
    for ident in ids:
        result = _run_container_capture(["start", ident])
        if result.returncode != 0:
            _print_completed(result)
            rc = result.returncode
            continue
        started.append(ident)
        sys.stdout.write(result.stdout or f"{ident}\n")
    _refresh_compose_hosts_after_start(started, "start")
    return rc


def cmd_stop(argv: list[str]) -> int:
    timeout = None
    stop_signal = None
    ids: list[str] = []
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current == "--":
            ids.extend(tokens[i + 1:])
            break
        expanded = _split_short_cluster(current, value_flags="ts")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-t", "--time", "--timeout"):
            timeout, i = _consume_value(tokens, i, arg, value)
            continue
        elif arg in ("-s", "--signal"):
            stop_signal, i = _consume_value(tokens, i, arg, value)
            continue
        elif current.startswith("-"):
            return _die(f"unsupported stop option: {current}", 64)
        else:
            ids.append(current)
        i += 1
    if not ids:
        return _die("stop requires at least one container", 64)

    rc = 0
    for ident in ids:
        args = ["stop"]
        if timeout is not None:
            args.extend(["--time", timeout])
        if stop_signal is not None:
            args.extend(["--signal", stop_signal])
        args.append(ident)
        result = _run_container_capture(args)
        if result.returncode != 0:
            _print_completed(result)
            rc = result.returncode
            continue
        sys.stdout.write(result.stdout or f"{ident}\n")
    return rc


def cmd_rm(argv: list[str]) -> int:
    force = False
    ids: list[str] = []
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        raw = tokens[i]
        if raw == "--":
            ids.extend(tokens[i + 1:])
            break
        expanded = _split_short_cluster(raw, bool_flags="f")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(raw)
        if arg in ("-f", "--force"):
            force = _parse_bool_flag(arg, value)
        elif raw.startswith("-"):
            return _die(f"unsupported rm option: {raw}", 64)
        else:
            ids.append(raw)
        i += 1
    if not ids:
        return _die("rm requires at least one container", 64)

    rc = 0
    for ident in ids:
        args = ["rm"]
        if force:
            args.append("--force")
        args.append(ident)
        result = _run_container_capture(args)
        if result.returncode != 0:
            _print_completed(result)
            rc = result.returncode
            continue
        sys.stdout.write(result.stdout or f"{ident}\n")
    return rc


def cmd_exec(argv: list[str]) -> int:
    opts: list[str] = []
    bool_state: dict[str, bool] = {}
    bool_slots: dict[str, int] = {}
    ident = None
    command: list[str] = []

    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current == "--":
            if i + 1 >= len(tokens):
                return _die("exec requires a container", 64)
            ident = tokens[i + 1]
            command = tokens[i + 2:]
            break
        if not current.startswith("-"):
            ident = current
            command = tokens[i + 1:]
            break
        expanded = _split_short_cluster(
            current, bool_flags="dit", value_flags="euw"
        )
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-d", "--detach"):
            _record_bool_opt(
                opts, bool_state, bool_slots, "--detach", _parse_bool_flag(arg, value)
            )
        elif arg in ("-i", "--interactive"):
            _record_bool_opt(
                opts, bool_state, bool_slots, "-i", _parse_bool_flag(arg, value)
            )
        elif arg in ("-t", "--tty"):
            _record_bool_opt(
                opts, bool_state, bool_slots, "-t", _parse_bool_flag(arg, value)
            )
        elif arg in ("--env", "-e"):
            val, i = _consume_value(tokens, i, arg, value)
            opts.extend(["-e", val])
            continue
        elif arg == "--env-file":
            val, i = _consume_value(tokens, i, arg, value)
            opts.extend(["--env-file", val])
            continue
        elif arg in ("--user", "-u"):
            val, i = _consume_value(tokens, i, arg, value)
            opts.extend(["--user", val])
            continue
        elif arg in ("--workdir", "-w"):
            val, i = _consume_value(tokens, i, arg, value)
            opts.extend(["-w", val])
            continue
        else:
            return _die(f"unsupported exec option: {current}", 64)
        i += 1

    if ident is None:
        return _die("exec requires a container", 64)
    if not command:
        return _die("exec requires a command", 64)

    interactive = bool_state.get("-i", False)
    final_opts = _finalize_bool_opts(opts, bool_state, bool_slots)
    return _run_container_passthrough(
        ["exec", *final_opts, ident, *command],
        stdin=sys.stdin if interactive else subprocess.DEVNULL,
    )


def cmd_create(argv: list[str]) -> int:
    # Some callers probe storage-opt support. Docker returns 125 when the driver lacks it.
    if "--storage-opt" in argv or any(arg.startswith("--storage-opt=") for arg in argv):
        return _die("Docker --storage-opt probe is unsupported by Apple container", 125)
    opts, image, command, detach, name = _parse_run_options(argv)
    if detach:
        return _die("create does not take -d/--detach", 64)
    result = _run_container_capture(["create", *opts, image, *command])
    return _print_new_container_id(result, name)


def cmd_logs(argv: list[str]) -> int:
    opts: list[str] = []
    bool_state: dict[str, bool] = {}
    bool_slots: dict[str, int] = {}
    ident = None
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        expanded = _split_short_cluster(current, bool_flags="f", value_flags="n")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-f", "--follow"):
            _record_bool_opt(
                opts, bool_state, bool_slots, "--follow", _parse_bool_flag(arg, value)
            )
        elif arg in ("-n", "--tail"):
            value, i = _consume_value(tokens, i, arg, value)
            # Docker's default `--tail all` maps to Apple's "omit -n" (print all).
            if value != "all":
                opts.extend(["-n", value])
            continue
        elif arg == "--boot":
            _record_bool_opt(
                opts, bool_state, bool_slots, "--boot", _parse_bool_flag(arg, value)
            )
        elif current.startswith("-"):
            return _die(
                f"unsupported docker logs option for Apple container: {current}",
                64,
            )
        else:
            ident = current
        i += 1
    if ident is None:
        return _die("logs requires a container", 64)
    final_opts = _finalize_bool_opts(opts, bool_state, bool_slots)
    return _run_container_passthrough(["logs", *final_opts, ident])


def cmd_stats(argv: list[str]) -> int:
    opts: list[str] = []
    targets: list[str] = []
    i = 0
    while i < len(argv):
        arg, value = _split_long(argv[i])
        if arg == "--no-stream":
            if _parse_bool_flag(arg, value):
                opts.append("--no-stream")
        elif arg == "--format":
            value, i = _consume_value(argv, i, arg, value)
            if _is_go_template(value):
                return _die(
                    "docker stats Go-template --format is unsupported by Apple "
                    "container; --format accepts json|table|yaml|toml",
                    64,
                )
            opts.extend(["--format", value])
            continue
        elif argv[i].startswith("-"):
            return _die(f"unsupported docker stats option for Apple container: {argv[i]}", 64)
        else:
            targets.append(argv[i])
        i += 1
    return _run_container_passthrough(["stats", *opts, *targets])


def cmd_cp(argv: list[str]) -> int:
    paths: list[str] = []
    for arg in argv:
        if arg in ("-a", "--archive", "-L", "--follow-link"):
            return _die(f"unsupported docker cp option for Apple container: {arg}", 64)
        if arg.startswith("-") and arg != "-":
            return _die(f"unsupported docker cp option: {arg}", 64)
        paths.append(arg)
    if len(paths) != 2:
        return _die("cp requires SRC and DEST paths", 64)
    return _run_container_passthrough(["copy", *paths])


def cmd_restart(argv: list[str]) -> int:
    timeout = None
    ids: list[str] = []
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current == "--":
            ids.extend(tokens[i + 1:])
            break
        expanded = _split_short_cluster(current, value_flags="t")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-t", "--time", "--timeout"):
            timeout, i = _consume_value(tokens, i, arg, value)
            continue
        elif current.startswith("-"):
            return _die(f"unsupported restart option: {current}", 64)
        else:
            ids.append(current)
        i += 1
    if not ids:
        return _die("restart requires at least one container", 64)

    # Apple container has no `restart`; compose it from stop + start. Stateless.
    rc = 0
    restarted: list[str] = []
    for ident in ids:
        stop_args = ["stop"]
        if timeout is not None:
            stop_args.extend(["--time", timeout])
        stop_args.append(ident)
        stopped = _run_container_capture(stop_args)
        if stopped.returncode != 0:
            _print_completed(stopped)
            rc = stopped.returncode
            continue
        started = _run_container_capture(["start", ident])
        if started.returncode != 0:
            _print_completed(started)
            rc = started.returncode
            continue
        restarted.append(ident)
        sys.stdout.write(started.stdout or f"{ident}\n")
    _refresh_compose_hosts_after_start(restarted, "restart")
    return rc


def cmd_export(argv: list[str]) -> int:
    output = None
    ident = None
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        expanded = _split_short_cluster(current, value_flags="o")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-o", "--output"):
            output, i = _consume_value(tokens, i, arg, value)
            continue
        elif current.startswith("-"):
            return _die(
                f"unsupported docker export option for Apple container: {current}",
                64,
            )
        else:
            ident = current
        i += 1
    if ident is None:
        return _die("export requires a container", 64)
    args = ["export"]
    if output is not None:
        args.extend(["-o", output])
    args.append(ident)
    return _run_container_passthrough(args)


def cmd_commit(argv: list[str]) -> int:
    positionals: list[str] = []
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        if current == "--":
            positionals.extend(tokens[i + 1:])
            break
        expanded = _split_short_cluster(
            current, bool_flags="p", value_flags="acm"
        )
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, _inline_value = _split_long(current)
        if arg in (
            "-a",
            "--author",
            "-c",
            "--change",
            "-m",
            "--message",
            "-p",
            "--pause",
            "--no-pause",
        ):
            return _die(
                f"unsupported docker commit option for Apple container: {arg}",
                64,
            )
        if current.startswith("-"):
            return _die(f"unsupported docker commit option: {current}", 64)
        positionals.append(current)
        i += 1
    if len(positionals) != 2:
        return _die("commit requires CONTAINER and REPOSITORY[:TAG]", 64)
    return _run_container_passthrough(["commit", positionals[0], positionals[1]])


def cmd_login(argv: list[str]) -> int:
    opts: list[str] = []
    server = None
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        expanded = _split_short_cluster(current, value_flags="up")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        arg, value = _split_long(current)
        if arg in ("-u", "--username"):
            value, i = _consume_value(tokens, i, arg, value)
            opts.extend(["--username", value])
            continue
        elif arg == "--password-stdin":
            if _parse_bool_flag(arg, value):
                opts.append("--password-stdin")
        elif arg in ("-p", "--password"):
            return _die(
                "docker login -p/--password is unsupported; use --password-stdin",
                64,
            )
        elif current.startswith("-"):
            return _die(
                f"unsupported docker login option for Apple container: {current}",
                64,
            )
        else:
            server = current
        i += 1
    if server is None:
        return _die("login requires a registry server (Apple container has no default registry)", 64)
    # Apple persists the credential; the shim keeps nothing.
    return _run_container_passthrough(["registry", "login", *opts, server])


def cmd_logout(argv: list[str]) -> int:
    servers = [a for a in argv if not a.startswith("-")]
    flags = [a for a in argv if a.startswith("-")]
    if flags:
        return _die(f"unsupported docker logout option for Apple container: {flags[0]}", 64)
    if len(servers) != 1:
        return _die("logout requires a registry server", 64)
    return _run_container_passthrough(["registry", "logout", servers[0]])


def cmd_family(family: str, argv: list[str]) -> int:
    """Thin passthrough for Apple subcommand families (network, volume)."""
    allowed = {"create", "ls", "list", "rm", "delete", "inspect", "prune"}
    if not argv:
        return _unsupported(family)
    sub, rest = argv[0], argv[1:]
    if sub not in allowed:
        return _die(f"unsupported docker {family} subcommand for Apple container: {sub}", 64)
    if sub in ("ls", "list"):
        for idx, token in enumerate(rest):
            key, val = _split_long(token)
            if key == "--format":
                fmt = val if val is not None else (rest[idx + 1] if idx + 1 < len(rest) else "")
                if _is_go_template(fmt):
                    return _die(
                        f"docker {family} ls Go-template --format is unsupported by Apple "
                        "container; --format accepts json|table|yaml|toml",
                        64,
                    )
    return _run_container_passthrough([family, sub, *rest])


def cmd_system(argv: list[str]) -> int:
    if not argv:
        return _unsupported("system")
    sub, rest = argv[0], argv[1:]
    if sub == "info":
        return cmd_info(rest)
    if sub == "prune":
        return cmd_system_prune(rest)
    if sub == "df":
        return cmd_system_df(rest)
    return _die(f"unsupported docker system subcommand for Apple container: {sub}", 64)


def cmd_system_df(argv: list[str]) -> int:
    args = ["system", "df"]
    i = 0
    while i < len(argv):
        arg, value = _split_long(argv[i])
        if arg == "--format":
            if value is None:
                value, i = _take_value(argv, i, arg)
            else:
                i += 1
            if _is_go_template(value):
                return _die(
                    "docker system df Go-template --format is unsupported by "
                    "Apple container; --format accepts json|table|yaml|toml",
                    64,
                )
            args.extend(["--format", value])
            continue
        if argv[i].startswith("-"):
            return _die(f"unsupported docker system df option: {argv[i]}", 64)
        return _die(f"system df takes no positional arguments: {argv[i]}", 64)
    return _run_container_passthrough(args)


def cmd_container_prune(argv: list[str]) -> int:
    for arg in argv:
        key, inline_value = _split_long(arg)
        if key in ("-f", "--force"):
            _parse_bool_flag(key, inline_value)
            continue  # Apple prune is already non-interactive
        if key == "--filter":
            return _die("docker container prune filters are unsupported", 64)
        if arg.startswith("-"):
            return _die(f"unsupported docker container prune option: {arg}", 64)
        return _die(f"container prune takes no positional arguments: {arg}", 64)
    return _run_container_passthrough(["prune"])


def cmd_system_prune(argv: list[str]) -> int:
    prune_volumes = False
    prune_all_images = False
    tokens = list(argv)
    i = 0
    while i < len(tokens):
        current = tokens[i]
        expanded = _split_short_cluster(current, bool_flags="af")
        if expanded is not None:
            tokens[i : i + 1] = expanded
            continue
        key, inline_value = _split_long(current)
        if key == "--volumes":
            prune_volumes = _parse_bool_flag(key, inline_value)
        elif key in ("-a", "--all"):
            prune_all_images = _parse_bool_flag(key, inline_value)
        elif key in ("-f", "--force"):
            _parse_bool_flag(key, inline_value)
        elif current.startswith("-"):
            return _die(f"unsupported docker system prune option: {current}", 64)
        else:
            return _die(f"system prune takes no positional arguments: {current}", 64)
        i += 1

    # Map to Apple's per-resource prune subcommands. Non-interactive by nature.
    image_prune = ["image", "prune", "--all"] if prune_all_images else ["image", "prune"]
    steps = [["prune"], image_prune, ["network", "prune"]]
    if prune_volumes:
        steps.append(["volume", "prune"])
    rc = 0
    for step in steps:
        result = _run_container_capture(step)
        _print_completed(result)
        if result.returncode != 0:
            rc = result.returncode
    return rc


def cmd_proxy(container_args: list[str]) -> int:
    return _run_container_passthrough(container_args)


def print_help() -> None:
    print("docker-for-apple-container: Docker CLI subset over Apple container")
    print(f"Supported runtime: Apple container {SUPPORTED_CONTAINER_VERSION} only")
    print()
    print("Translated:  version, info, build, run, create, ps, inspect,")
    print("             images, image inspect, port, start, exec, stop, restart, rm,")
    print("             logs, cp, stats, export, commit, login, logout,")
    print("             system info/df/prune, container prune")
    print("Container:   container inspect, container port, container prune, container commit")
    print("Inspect fmt: field paths, literal text, and json; not full Go templates")
    print("Compose:     compose up/down/ps/logs/build/pull/exec/start/stop/")
    print("             restart/rm/config/ls (stateless;")
    print("             project state lives in Apple container labels)")
    print("Passthrough: pull, push, tag, save, load, rmi, image pull/rm/tag/")
    print("             push/save/load/prune, network <sub>, volume <sub>, kill")
    print("Unsupported Docker commands and flags fail with a clear, explicit error.")


def _dispatch(argv: list[str]) -> int:
    if not argv:
        print_help()
        return 0
    if argv[0] in ("-h", "--help"):
        print_help()
        return 0
    if argv[0] in ("-v", "--version"):
        cli = _run_container_capture(["--version"])
        _print_completed(cli)
        return cli.returncode

    command = argv[0]
    rest = argv[1:]
    if command == "version":
        return cmd_version(rest)
    if command == "info":
        return cmd_info(rest)
    if command == "image":
        return cmd_image(rest)
    if command == "images":
        return cmd_image(["ls", *rest])
    if command == "pull":
        return cmd_image(["pull", *rest])
    if command == "build":
        return cmd_build(rest)
    if command == "ps":
        return cmd_ps(rest)
    if command == "inspect":
        return cmd_inspect(rest)
    if command == "container":
        return cmd_container(rest)
    if command == "port":
        return cmd_port(rest)
    if command == "run":
        return cmd_run(rest)
    if command == "start":
        return cmd_start(rest)
    if command == "stop":
        return cmd_stop(rest)
    if command in ("rm", "delete"):
        return cmd_rm(rest)
    if command == "exec":
        return cmd_exec(rest)
    if command == "create":
        return cmd_create(rest)
    if command == "logs":
        return cmd_logs(rest)
    if command in ("cp", "copy"):
        return cmd_cp(rest)
    if command == "stats":
        return cmd_stats(rest)
    if command == "restart":
        return cmd_restart(rest)
    if command == "rmi":
        return cmd_image(["rm", *rest])
    if command in ("tag", "push", "save", "load"):
        return cmd_image([command, *rest])
    if command == "export":
        return cmd_export(rest)
    if command == "commit":
        return cmd_commit(rest)
    if command == "login":
        return cmd_login(rest)
    if command == "logout":
        return cmd_logout(rest)
    if command in ("network", "volume"):
        return cmd_family(command, rest)
    if command == "system":
        return cmd_system(rest)
    if command == "kill":
        return cmd_proxy([command, *rest])
    if command == "compose":
        from . import compose

        return compose.main(rest)
    return _unsupported(command)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        rc = _normalize_returncode(_dispatch(argv))
        if sys.stdout is not None:
            sys.stdout.flush()
        return rc
    except ShimError as exc:
        return _die(str(exc), exc.code)
    except BrokenPipeError:
        if sys.stdout is not None:
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull, sys.stdout.fileno())
                finally:
                    os.close(devnull)
            except (OSError, ValueError, AttributeError):
                pass
        return 141
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
