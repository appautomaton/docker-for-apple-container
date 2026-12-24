"""`docker compose` subset over Apple `container` — stateless orchestration.

State model
-----------
This module persists **nothing** on the macOS host. There is no sidecar
file, project registry, SQLite database, or cache owned by the shim. All
durable state lives in Apple `container` (the containers, the project
networks, and named volumes), annotated with Docker-compatible labels:

    com.docker.compose.project           the project a resource belongs to
    com.docker.compose.service           the service a container implements
    com.docker.compose.container-number  always 1 (no replicas)
    com.docker.compose.oneoff            always "False"

Every runtime verb reconstructs the project by querying Apple and filtering on
these labels — exactly the schema Docker Compose itself uses. `up`, `pull`,
`build`, and `config` require the compose file. `down`, `start`, `stop`,
`restart`, and `rm` use it for dependency order when available, with stable
service-name order from labels as a fallback. `ps`, `logs`, `exec`, and `ls`
need only the runtime labels.

Service discovery
-----------------
Apple `container` does not resolve service names by DNS without an admin
`container system dns` domain, and has no `--add-host`. The shim closes the
gap in two layers, both writing only to **each container's own ephemeral
/etc/hosts** (gone when the container is removed — the macOS host's
/etc/hosts and resolver are never touched):

1. **Boot-time, for dependencies.** Services start in `depends_on` order, so
   by the time a dependent service launches its dependencies' addresses are
   already known. The dependent's entrypoint is wrapped in a `/bin/sh`
   prelude that writes ``<ip> <dependency>`` lines before exec'ing the real
   process — so an app that dials its database in its first millisecond
   still resolves the name. (Post-start injection alone loses that race:
   the app crashes before `container exec` can land, and Apple `container`
   has no restart policies to save it.) Opt out per service with
   ``x-shim-boot-hosts: false``.

2. **Post-start, for all peers.** After everything is up, ``<ip> <service>``
   lines for the whole project are appended idempotently into every
   container via `container exec` — covering peers that are not declared
   dependencies.

Both layers also publish ``host.docker.internal`` and
``gateway.docker.internal`` -> the container's gateway (which, on Apple
`container`, is the macOS host). Docker Desktop does this automatically on
macOS/Windows; reproducing it here lets images that dial the host by that
name work unchanged.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Optional

from ._runtime import (
    ShimError,
    _consume_value,
    _container_bin,
    _die,
    _inspect_container_item,
    _is_host_path,
    _load_container_rows,
    _normalize_cpus,
    _normalize_memory,
    _parse_bool_flag,
    _print_completed,
    _run_container_capture,
    _run_container_passthrough,
    _select_image_variant,
    _split_long,
    _tmpfs_path,
    _without_cidr,
)


# --------------------------------------------------------------------------- #
# Label schema (Docker Compose's own keys — Apple stores them verbatim).
# --------------------------------------------------------------------------- #

LABEL_PROJECT = "com.docker.compose.project"
LABEL_SERVICE = "com.docker.compose.service"
LABEL_NUMBER = "com.docker.compose.container-number"
LABEL_ONEOFF = "com.docker.compose.oneoff"

SUPPORTED_COMPOSE_FILENAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)

SUPPORTED_TOP_LEVEL_KEYS = {"name", "services", "networks", "volumes"}
TOLERATED_TOP_LEVEL_KEYS = {"version"}
UNSUPPORTED_TOP_LEVEL_KEYS = {
    "secrets": "top-level secrets are not supported by Apple container",
    "configs": "top-level configs are not supported by Apple container",
}

SUPPORTED_SERVICE_KEYS = {
    "image",
    "build",
    "container_name",
    "command",
    "entrypoint",
    "environment",
    "env_file",
    "ports",
    "volumes",
    "tmpfs",
    "networks",
    "depends_on",
    "labels",
    "dns",
    "dns_search",
    "dns_opt",
    "platform",
    "user",
    "working_dir",
    "read_only",
    "init",
    "tty",
    "stdin_open",
    "shm_size",
    "cap_add",
    "cap_drop",
    "ulimits",
    "cpus",
    "mem_limit",
    "deploy",
}

REJECTED_SERVICE_KEYS = {
    "network_mode": "network_mode is not supported by Apple container",
    "profiles": "compose profiles are not supported",
}

# Compose keys that have no verified Apple `container` equivalent. They are
# parsed (so the file is valid) but not applied; `up` warns once per service
# so the user is never misled into thinking they took effect.
UNSUPPORTED_SERVICE_KEYS = {
    "restart": "restart policies are not supported by Apple container",
    "healthcheck": "healthchecks are not enforced (depends_on is treated as ordering only)",
    "privileged": "privileged mode is not supported by Apple container",
    "hostname": "custom hostname is not supported by Apple container",
    "secrets": "secrets are a Swarm feature with no Apple container equivalent",
    "configs": "configs are a Swarm feature with no Apple container equivalent",
    "extra_hosts": "extra_hosts is not yet translated",
    "devices": "device mapping is not supported by Apple container",
    "sysctls": "sysctls are not supported by Apple container",
    "logging": "logging drivers are not supported by Apple container",
    "expose": "expose has no effect in Apple container",
    "stop_signal": "stop_signal is not supported by Apple container",
    "stop_grace_period": "stop_grace_period is not supported by Apple container",
    "domainname": "domainname is not supported by Apple container",
    "mac_address": "mac_address is not supported by Apple container",
    "security_opt": "security_opt is not supported by Apple container",
    "pids_limit": "pids_limit is not supported by Apple container",
    "mem_reservation": "mem_reservation is not supported by Apple container",
    "pull_policy": "pull_policy is not supported by Apple container",
    "links": "legacy links are not supported (service-name discovery is automatic)",
    "group_add": "group_add is not supported by Apple container",
    "ipc": "ipc mode is not supported by Apple container",
    "pid": "pid namespace mode is not supported by Apple container",
    "oom_score_adj": "oom_score_adj is not supported by Apple container",
    "cpu_shares": "cpu_shares is not supported by Apple container (use cpus)",
    "runtime": "custom runtime is not supported by Apple container",
}

SUPPORTED_BUILD_KEYS = {
    "context",
    "dockerfile",
    "args",
    "target",
    "platforms",
    "labels",
}

UNSUPPORTED_BUILD_KEYS = {
    "cache_from": "build cache_from is not supported by Apple container",
    "cache_to": "build cache_to is not supported by Apple container",
    "network": "build network is not supported by Apple container",
    "ssh": "build ssh is not supported by Apple container",
    "secrets": "build secrets are not supported in compose build",
    "extra_hosts": "build extra_hosts is not supported by Apple container",
    "shm_size": "build shm_size is not supported by Apple container",
    "ulimits": "build ulimits are not supported by Apple container",
    "additional_contexts": "build additional_contexts is not supported by Apple container",
    "dockerfile_inline": "build dockerfile_inline is not supported by Apple container",
    "pull": "build pull is not supported in compose build",
    "no_cache": "build no_cache is not supported in compose build",
}

# Per-service escape hatch: `x-shim-boot-hosts: false` skips the boot-time
# /etc/hosts entrypoint wrapper for that service (post-start injection still
# applies). For `depends_on` services whose image has no /bin/sh.
BOOT_HOSTS_KEY = "x-shim-boot-hosts"


# ========================================================================== #
# Minimal YAML 1.2 parser (compose subset)
#
# A hand-rolled, dependency-free parser covering the YAML that compose files
# actually use: indentation-based block maps and sequences, inline flow
# collections (``[a, b]`` / ``{k: v}``), quoted and bare scalars, and ``#``
# comments. Unsupported YAML features (anchors, aliases, merge keys,
# multi-document streams, and ``|``/``>`` block scalars) are rejected with
# exit 64 rather than misparsed.
# ========================================================================== #

_INT_RE = re.compile(r"[-+]?(?:0|[1-9][0-9]*)")
_FLOAT_RE = re.compile(
    r"[-+]?(?:0|[1-9][0-9]*)(?:\.[0-9]+[eE][-+]?[0-9]+|\.[0-9]+|[eE][-+]?[0-9]+)"
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_DOUBLE_QUOTE_ESCAPES: dict[str, str] = {
    "\\": "\\",
    '"': '"',
    "/": "/",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    "0": "\0",
}
_HEX_ESCAPES: dict[str, int] = {"x": 2, "u": 4, "U": 8}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _scan_quoted(text: str, start: int) -> int:
    """Return index of the closing quote matching ``text[start]``."""
    quote = text[start]
    i = start + 1
    n = len(text)
    if quote == '"':
        while i < n:
            ch = text[i]
            if ch == "\\":
                if i + 1 >= n:
                    raise ShimError(
                        f"compose: unterminated escape in quoted string near {text[start:]!r}",
                        64,
                    )
                i += 2
                continue
            if ch == '"':
                return i
            i += 1
        raise ShimError(
            f"compose: unterminated double-quoted string near {text[start:]!r}",
            64,
        )
    while i < n:
        if text[i] == "'":
            if i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    raise ShimError(
        f"compose: unterminated single-quoted string near {text[start:]!r}",
        64,
    )


def _is_seq_line(content: str) -> bool:
    return content == "-" or content.startswith(("- ", "-\t"))


def _strip_comment(line: str) -> str:
    """Drop a trailing ``#`` comment, respecting YAML quoted scalars."""
    i = 0
    n = len(line)
    expect_scalar = True
    flow_depth = 0
    seen_block_colon = False
    after_quote = False
    while i < n:
        ch = line[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
            return line[:i]
        if expect_scalar:
            if ch in ("'", '"'):
                i = _scan_quoted(line, i) + 1
                expect_scalar = False
                after_quote = True
                continue
            if ch in ("[", "{"):
                flow_depth += 1
                expect_scalar = True
                after_quote = False
                i += 1
                continue
            if (
                flow_depth == 0
                and not seen_block_colon
                and ch == "-"
                and (i + 1 == n or line[i + 1] in (" ", "\t"))
            ):
                expect_scalar = True
                after_quote = False
                i += 1
                continue
            if flow_depth > 0 and ch in ("]", "}"):
                flow_depth -= 1
                expect_scalar = False
                after_quote = False
                i += 1
                continue
            expect_scalar = False
            after_quote = False
            if (
                flow_depth == 0
                and not seen_block_colon
                and ch == ":"
                and (i + 1 == n or line[i + 1] in (" ", "\t"))
            ):
                seen_block_colon = True
                expect_scalar = True
            i += 1
            continue

        if flow_depth > 0:
            if ch in ("]", "}"):
                flow_depth -= 1
                after_quote = False
            elif ch == ",":
                expect_scalar = True
                after_quote = False
            elif ch == ":" and (
                i + 1 == n
                or line[i + 1] in (" ", "\t", ",", "]", "}")
                or after_quote
            ):
                expect_scalar = True
                after_quote = False
            else:
                after_quote = False
            i += 1
            continue

        if (
            not seen_block_colon
            and ch == ":"
            and (i + 1 == n or line[i + 1] in (" ", "\t"))
        ):
            seen_block_colon = True
            expect_scalar = True
            after_quote = False
        else:
            after_quote = False
        i += 1
    return line


def _reject_block_scalar_header(content: str) -> None:
    """Reject ``|``/``>`` block-scalar headers before scanning subsequent body lines."""
    cur = content
    while _is_seq_line(cur):
        cur = cur[1:].strip()
        if not cur:
            return
    if cur and cur[0] in ("|", ">"):
        raise ShimError(
            f"compose: YAML block scalars are not supported near {cur!r}",
            64,
        )
    if not cur.startswith(("[", "{")):
        kv = _split_key(cur)
        if kv is not None and kv[1] and kv[1][0] in ("|", ">"):
            raise ShimError(
                f"compose: YAML block scalars are not supported near {kv[1]!r}",
                64,
            )


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Return ``(indent, content)`` for every non-blank, non-comment line."""
    out: list[tuple[int, str]] = []
    seen_doc_start = False
    for raw in text.splitlines():
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip():
            continue
        leading = stripped[: len(stripped) - len(stripped.lstrip(" \t"))]
        if "\t" in leading:
            raise ShimError(
                f"compose: tabs are not allowed for indentation near {stripped.strip()!r}",
                64,
            )
        indent = len(leading)
        content = stripped[indent:]
        if content == "..." or content.startswith(("... ", "...\t")):
            raise ShimError(
                "compose: YAML document-end marker ('...') is not supported",
                64,
            )
        if content == "---":
            if seen_doc_start or out:
                raise ShimError(
                    "compose: multi-document YAML streams ('---') are not supported",
                    64,
                )
            seen_doc_start = True
            continue
        if content.startswith(("--- ", "---\t")):
            raise ShimError(
                "compose: inline YAML document markers ('--- ...') are not supported",
                64,
            )
        _reject_block_scalar_header(content)
        out.append((indent, content))
    return out


def _split_key(content: str, *, flow: bool = False) -> tuple[str, str] | None:
    """Split ``key: value`` at the first unquoted colon. None if not a map line."""
    i = 0
    n = len(content)
    after_quote = False
    if n > 0 and content[0] in ("'", '"'):
        i = _scan_quoted(content, 0) + 1
        after_quote = True
    while i < n:
        ch = content[i]
        if ch == ":" and (
            i + 1 == n
            or content[i + 1] in (" ", "\t")
            or (flow and after_quote)
        ):
            return content[:i].strip(), content[i + 1 :].strip()
        if ch not in (" ", "\t"):
            after_quote = False
        i += 1
    return None


def _unescape_double_quoted(inner: str) -> str:
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            raise ShimError(
                f"compose: unterminated escape in double-quoted string: {inner!r}",
                64,
            )
        esc = inner[i + 1]
        mapped = _DOUBLE_QUOTE_ESCAPES.get(esc)
        if mapped is not None:
            out.append(mapped)
            i += 2
            continue
        hex_width = _HEX_ESCAPES.get(esc)
        if hex_width is not None:
            end = i + 2 + hex_width
            if end > n:
                raise ShimError(
                    f"compose: truncated \\{esc} escape in double-quoted string: {inner!r}",
                    64,
                )
            hex_part = inner[i + 2 : end]
            if not all(c in _HEX_DIGITS for c in hex_part):
                raise ShimError(
                    f"compose: invalid \\{esc}{hex_part} escape in double-quoted string",
                    64,
                )
            codepoint = int(hex_part, 16)
            if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
                raise ShimError(
                    f"compose: invalid Unicode scalar value \\{esc}{hex_part}",
                    64,
                )
            out.append(chr(codepoint))
            i = end
            continue
        raise ShimError(
            f"compose: unsupported escape sequence '\\{esc}' in double-quoted string",
            64,
        )
    return "".join(out)


def _scalar(token: str) -> Any:
    """Type a YAML 1.2 scalar token."""
    token = token.strip()
    if token and token[0] in ("'", '"'):
        end = _scan_quoted(token, 0)
        if end != len(token) - 1:
            raise ShimError(
                f"compose: unexpected trailing characters after quoted scalar: {token!r}",
                64,
            )
        if token[0] == "'":
            return token[1:-1].replace("''", "'")
        return _unescape_double_quoted(token[1:-1])
    if token in ("true", "True", "TRUE"):
        return True
    if token in ("false", "False", "FALSE"):
        return False
    if token in ("null", "Null", "NULL", "~", ""):
        return None
    if _INT_RE.fullmatch(token):
        return int(token)
    if _FLOAT_RE.fullmatch(token):
        return float(token)
    return token


def _find_matching_flow_end(token: str) -> int:
    """Return index of the closing delimiter matching ``token[0]`` (``[`` or ``{``)."""
    stack: list[str] = []
    expect_scalar = True
    after_quote = False
    i = 0
    n = len(token)
    while i < n:
        ch = token[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch in ("'", '"') and expect_scalar:
            i = _scan_quoted(token, i) + 1
            expect_scalar = False
            after_quote = True
            continue
        if ch == "[":
            stack.append("]")
            expect_scalar = True
            after_quote = False
        elif ch == "{":
            stack.append("}")
            expect_scalar = True
            after_quote = False
        elif ch in ("]", "}"):
            if not stack or stack[-1] != ch:
                raise ShimError(
                    f"compose: mismatched flow delimiter {ch!r} in {token!r}",
                    64,
                )
            stack.pop()
            if not stack:
                return i
            expect_scalar = False
            after_quote = False
        elif ch == ",":
            expect_scalar = True
            after_quote = False
        elif ch == ":" and (
            i + 1 == n
            or token[i + 1] in (" ", "\t", ",", "]", "}")
            or after_quote
        ):
            expect_scalar = True
            after_quote = False
        else:
            expect_scalar = False
            after_quote = False
        i += 1
    raise ShimError(f"compose: unclosed flow collection in {token!r}", 64)


def _split_flow(body: str) -> list[str]:
    """Split a flow collection body on top-level commas, respecting nesting."""
    parts: list[str] = []
    stack: list[str] = []
    buf: list[str] = []
    expect_scalar = True
    after_quote = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch in ("'", '"') and expect_scalar:
            end = _scan_quoted(body, i)
            buf.append(body[i : end + 1])
            i = end + 1
            expect_scalar = False
            after_quote = True
            continue
        if ch == "[":
            stack.append("]")
            buf.append(ch)
            expect_scalar = True
            after_quote = False
        elif ch == "{":
            stack.append("}")
            buf.append(ch)
            expect_scalar = True
            after_quote = False
        elif ch in ("]", "}"):
            if not stack or stack[-1] != ch:
                raise ShimError(
                    f"compose: mismatched flow delimiter {ch!r} in {body!r}",
                    64,
                )
            stack.pop()
            buf.append(ch)
            expect_scalar = False
            after_quote = False
        elif ch == "," and not stack:
            item = "".join(buf).strip()
            if not item:
                raise ShimError(
                    f"compose: empty flow collection element near {body!r}",
                    64,
                )
            parts.append(item)
            buf = []
            expect_scalar = True
            after_quote = False
        elif ch == ",":
            buf.append(ch)
            expect_scalar = True
            after_quote = False
        elif ch == ":" and (
            i + 1 == n
            or body[i + 1] in (" ", "\t", ",", "]", "}")
            or after_quote
        ):
            buf.append(ch)
            expect_scalar = True
            after_quote = False
        elif ch in (" ", "\t"):
            buf.append(ch)
        else:
            buf.append(ch)
            expect_scalar = False
            after_quote = False
        i += 1
    if stack:
        raise ShimError(f"compose: unclosed flow delimiter in {body!r}", 64)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_value(token: str) -> Any:
    """Parse an inline value: flow sequence, flow mapping, or scalar."""
    token = token.strip()
    if not token:
        return None
    if token[0] in ("[", "{"):
        end = _find_matching_flow_end(token)
        if end != len(token) - 1:
            raise ShimError(
                f"compose: unexpected trailing content after flow collection: {token!r}",
                64,
            )
        if token[0] == "[":
            return [_parse_value(part) for part in _split_flow(token[1:-1])]
        result: dict[str, Any] = {}
        for part in _split_flow(token[1:-1]):
            kv = _split_key(part, flow=True)
            if kv is None:
                raise ShimError(
                    f"compose: expected 'key: value' in flow mapping near {part!r}",
                    64,
                )
            raw_key, raw_val = kv
            _validate_raw_key(raw_key, part)
            result[_as_str(_scalar(raw_key))] = _parse_value(raw_val) if raw_val else None
        return result
    if token[0] in ("|", ">"):
        raise ShimError(
            f"compose: YAML block scalars are not supported near {token!r}",
            64,
        )
    if token[0] == "&":
        raise ShimError(
            f"compose: YAML anchors are not supported near {token!r}",
            64,
        )
    if token[0] == "*":
        raise ShimError(
            f"compose: YAML aliases are not supported near {token!r}",
            64,
        )
    return _scalar(token)


def _validate_raw_key(raw_key: str, context: str) -> None:
    if not raw_key:
        raise ShimError(f"compose: empty mapping key near {context!r}", 64)
    if raw_key == "<<":
        raise ShimError("compose: YAML merge key '<<' is not supported", 64)
    if raw_key.startswith("&"):
        raise ShimError(
            f"compose: YAML anchors are not supported near {raw_key!r}",
            64,
        )
    if raw_key.startswith("*"):
        raise ShimError(
            f"compose: YAML aliases are not supported near {raw_key!r}",
            64,
        )


def _parse_block(lines: list[tuple[int, str]], i: int, indent: int) -> tuple[Any, int]:
    first = lines[i][1]
    if _is_seq_line(first):
        return _parse_seq(lines, i, indent)
    return _parse_map(lines, i, indent)


def _parse_map(lines: list[tuple[int, str]], i: int, indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while i < len(lines):
        ind, content = lines[i]
        if ind < indent:
            break
        if ind > indent:
            raise ShimError(f"compose: unexpected indentation near {content!r}", 64)
        kv = _split_key(content)
        if kv is None:
            raise ShimError(f"compose: expected 'key: value' near {content!r}", 64)
        raw_key, rest = kv
        _validate_raw_key(raw_key, content)
        key = _as_str(_scalar(raw_key))
        i += 1
        if rest:
            result[key] = _parse_value(rest)
            continue
        # Nested block: a deeper map/seq, or a sequence at the same indent.
        if i < len(lines):
            nind, ncontent = lines[i]
            if nind > indent:
                result[key], i = _parse_block(lines, i, nind)
                continue
            if nind == indent and _is_seq_line(ncontent):
                result[key], i = _parse_seq(lines, i, indent)
                continue
        result[key] = None
    return result, i


def _parse_seq(lines: list[tuple[int, str]], i: int, indent: int) -> tuple[list[Any], int]:
    result: list[Any] = []
    while i < len(lines):
        ind, content = lines[i]
        if ind != indent or not _is_seq_line(content):
            break
        after_dash = content[1:]
        item = after_dash.strip()
        i += 1
        if not item:
            if i < len(lines) and lines[i][0] > indent:
                value, i = _parse_block(lines, i, lines[i][0])
            else:
                value = None
            result.append(value)
            continue
        ws_after_dash = after_dash[: len(after_dash) - len(after_dash.lstrip(" \t"))]
        has_tab_after_dash = "\t" in ws_after_dash
        item_indent = indent + 1 + len(ws_after_dash)
        if _is_seq_line(item):
            if has_tab_after_dash and i < len(lines) and lines[i][0] > indent:
                raise ShimError(
                    f"compose: tab after '-' with continuation lines is not supported near {content!r}",
                    64,
                )
            sub: list[tuple[int, str]] = [(item_indent, item)]
            while i < len(lines) and lines[i][0] > indent:
                sub.append(lines[i])
                i += 1
            value, sub_end = _parse_seq(sub, 0, item_indent)
            if sub_end != len(sub):
                raise ShimError(
                    f"compose: unexpected indentation near {sub[sub_end][1]!r}",
                    64,
                )
            result.append(value)
            continue
        if not item.startswith(("[", "{")) and _split_key(item) is not None:
            # A mapping that begins inline after the dash: gather its inline
            # entry plus any deeper continuation lines into one synthetic map.
            if has_tab_after_dash and i < len(lines) and lines[i][0] > indent:
                raise ShimError(
                    f"compose: tab after '-' with continuation lines is not supported near {content!r}",
                    64,
                )
            sub = [(item_indent, item)]
            while i < len(lines) and lines[i][0] > indent:
                sub.append(lines[i])
                i += 1
            value, sub_end = _parse_map(sub, 0, item_indent)
            if sub_end != len(sub):
                raise ShimError(
                    f"compose: unexpected indentation near {sub[sub_end][1]!r}",
                    64,
                )
            result.append(value)
            continue
        result.append(_parse_value(item))
    return result, i


def parse_yaml(text: str) -> Any:
    """Parse a compose-subset YAML document into Python data."""
    lines = _logical_lines(text)
    if not lines:
        return {}
    value, end = _parse_block(lines, 0, lines[0][0])
    if end != len(lines):
        raise ShimError(f"compose: could not parse near {lines[end][1]!r}", 64)
    return value


# ========================================================================== #
# Environment interpolation (${VAR}, ${VAR:-default}, ${VAR:?msg}, ${VAR:+alt}, $$)
# ========================================================================== #


def _load_env_file(path: str, *, required: bool = False) -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                key, sep, value = line.partition("=")
                if not sep:
                    continue
                key = key.strip()
                if not key:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                env[key] = value
    except FileNotFoundError:
        if required:
            raise ShimError(f"compose: env file not found: {path}", 1)
        return {}
    except OSError as exc:
        raise ShimError(f"compose: failed to read env file {path}: {exc}", 1)
    return env


def _find_closing_brace(value: str, open_brace: int) -> int:
    """Find the ``}`` matching ``value[open_brace] == '{'`` with nesting."""
    depth = 1
    i = open_brace + 1
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "$" and i + 1 < n and value[i + 1] == "$":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ShimError(
        f"compose: unclosed interpolation expression in {value!r}",
        64,
    )


def _interpolate_str(value: str, env: dict[str, str]) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        if i + 1 < n and value[i + 1] == "$":  # $$ -> literal $
            out.append("$")
            i += 2
            continue
        if i + 1 < n and value[i + 1] == "{":
            close = _find_closing_brace(value, i + 1)
            expr = value[i + 2 : close]
            out.append(_resolve_expr(expr, env))
            i = close + 1
            continue
        # Bare $VAR form: must start with [A-Za-z_].
        match = _IDENT_RE.match(value, i + 1)
        if match:
            out.append(env.get(match.group(0), ""))
            i = match.end()
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _resolve_expr(expr: str, env: dict[str, str]) -> str:
    match = _IDENT_RE.match(expr)
    if not match:
        raise ShimError(
            f"compose: invalid interpolation expression: ${{{expr}}}",
            64,
        )
    name = match.group(0)
    rest = expr[match.end() :]
    if not rest:
        return env.get(name, "")

    for op in (":-", "-", ":?", "?", ":+", "+"):
        if rest.startswith(op):
            tail = rest[len(op) :]
            colon = op.startswith(":")
            kind = op[-1]
            is_set = (
                (name in env and env[name] != "") if colon else (name in env)
            )
            if kind == "-":
                if is_set:
                    return env[name]
                return _interpolate_str(tail, env)
            if kind == "?":
                if is_set:
                    return env[name]
                msg = _interpolate_str(tail, env)
                if msg:
                    raise ShimError(
                        f"compose: required variable {name!r} is unset: {msg}",
                        1,
                    )
                raise ShimError(
                    f"compose: required variable {name!r} is unset",
                    1,
                )
            if kind == "+":
                if is_set:
                    return _interpolate_str(tail, env)
                return ""

    raise ShimError(
        f"compose: unsupported interpolation expression: ${{{expr}}}",
        64,
    )


def _interpolate(obj: Any, env: dict[str, str]) -> Any:
    if isinstance(obj, str):
        return _interpolate_str(obj, env)
    if isinstance(obj, list):
        return [_interpolate(item, env) for item in obj]
    if isinstance(obj, dict):
        return {key: _interpolate(val, env) for key, val in obj.items()}
    return obj


# ========================================================================== #
# Project model
# ========================================================================== #


def _sanitize_project_name(raw: str) -> str:
    """Reduce a name to Docker's project charset: [a-z0-9_-]."""
    lowered = raw.lower()
    cleaned = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in lowered)
    cleaned = cleaned.lstrip("_-")
    return cleaned or "default"


def _as_str(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    return str(value)


def _as_bool(value: Any, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        if value in ("true", "True", "TRUE"):
            return True
        if value in ("false", "False", "FALSE"):
            return False
    raise ShimError(f"compose: invalid boolean value for {field}: {value!r}", 64)


def _validate_top_level_keys(doc: dict[str, Any]) -> None:
    for raw_key in doc:
        key = str(raw_key)
        if key == "include":
            raise ShimError("compose: top-level 'include' is not supported", 64)
        if (
            key in SUPPORTED_TOP_LEVEL_KEYS
            or key in TOLERATED_TOP_LEVEL_KEYS
            or key in UNSUPPORTED_TOP_LEVEL_KEYS
            or key.startswith("x-")
        ):
            continue
        raise ShimError(f"compose: unsupported top-level key: {key!r}", 64)


def _validate_service_keys(service_name: str, spec: dict[str, Any]) -> None:
    for raw_key in spec:
        key = str(raw_key)
        if key in REJECTED_SERVICE_KEYS:
            raise ShimError(
                f"compose: service {service_name!r}: '{key}' is not supported — "
                f"{REJECTED_SERVICE_KEYS[key]}",
                64,
            )
        if (
            key in SUPPORTED_SERVICE_KEYS
            or key in UNSUPPORTED_SERVICE_KEYS
            or key.startswith("x-")
        ):
            continue
        raise ShimError(
            f"compose: service {service_name!r} has unknown key: {key!r}",
            64,
        )


class Service:
    """A normalized compose service."""

    def __init__(self, name: str, spec: dict[str, Any]):
        self.name = name
        self.spec = spec
        self.depends_on = _parse_depends_on(spec.get("depends_on"), service_name=name)

    @property
    def container_name(self) -> str | None:
        value = self.spec.get("container_name")
        return _as_str(value) if value else None


def _parse_depends_on(value: Any, *, service_name: str = "") -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, dict):  # map form: {db: {condition: ...}}
        return [str(key) for key in value]
    raise ShimError(
        f"compose: service {service_name!r} 'depends_on' must be a list or mapping",
        64,
    )


class Project:
    """A parsed, interpolated compose project."""

    def __init__(self, name: str, doc: dict[str, Any], directory: str):
        self.name = name
        self.directory = directory
        self.doc = doc
        _validate_top_level_keys(doc)

        raw_services = doc.get("services")
        if raw_services is None:
            raw_services = {}
        if not isinstance(raw_services, dict):
            raise ShimError("compose: 'services' must be a mapping", 64)
        self.services: dict[str, Service] = {}
        for svc_name, spec in raw_services.items():
            if spec is None:
                spec = {}
            if not isinstance(spec, dict):
                raise ShimError(f"compose: service {svc_name!r} must be a mapping", 64)
            key = str(svc_name)
            _validate_service_keys(key, spec)
            self.services[key] = Service(key, spec)

        raw_networks = doc.get("networks")
        if raw_networks is None:
            self.networks: dict[str, Any] = {}
        elif isinstance(raw_networks, dict):
            for net_name, net_spec in raw_networks.items():
                if net_spec is not None and not isinstance(net_spec, dict):
                    raise ShimError(
                        f"compose: network {net_name!r} must be a mapping",
                        64,
                    )
            self.networks = raw_networks
        else:
            raise ShimError("compose: 'networks' must be a mapping", 64)

        raw_volumes = doc.get("volumes")
        if raw_volumes is None:
            self.volumes: dict[str, Any] = {}
        elif isinstance(raw_volumes, dict):
            for vol_name, vol_spec in raw_volumes.items():
                if vol_spec is not None and not isinstance(vol_spec, dict):
                    raise ShimError(
                        f"compose: volume {vol_name!r} must be a mapping",
                        64,
                    )
            self.volumes = raw_volumes
        else:
            raise ShimError("compose: 'volumes' must be a mapping", 64)

    def topo_sorted(self) -> list[Service]:
        """Services in dependency order (dependencies first), cycle-detected."""
        ordered: list[Service] = []
        done: set[str] = set()
        visiting: set[str] = set()

        def visit(name: str) -> None:
            if name in done:
                return
            if name in visiting:
                raise ShimError(f"compose: cyclic depends_on involving {name!r}", 64)
            service = self.services.get(name)
            if service is None:
                return  # depends_on a service not defined here — ignore, like Docker
            visiting.add(name)
            for dep in service.depends_on:
                visit(dep)
            visiting.discard(name)
            done.add(name)
            ordered.append(service)

        for svc_name in self.services:
            visit(svc_name)
        return ordered


# ========================================================================== #
# Loading & project-name resolution
# ========================================================================== #


def _find_compose_file(explicit: str | None, directory: str) -> str:
    if explicit:
        path = explicit if os.path.isabs(explicit) else os.path.join(directory, explicit)
        if not os.path.isfile(path):
            raise ShimError(f"compose: file not found: {explicit}", 1)
        return path
    for name in SUPPORTED_COMPOSE_FILENAMES:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate):
            return candidate
    raise ShimError(
        "compose: no compose file found "
        "(looked for compose.yaml, compose.yml, docker-compose.yaml, docker-compose.yml)",
        1,
    )


def _load_project(
    *,
    file: str | None,
    project_name: str | None,
    project_dir: str | None,
    env_file: str | None,
) -> Project:
    directory = os.path.abspath(project_dir or os.getcwd())
    compose_path = _find_compose_file(file, directory)
    project_dir_resolved = os.path.abspath(project_dir or os.path.dirname(compose_path))

    with open(compose_path, encoding="utf-8") as handle:
        raw_doc = parse_yaml(handle.read())
    if not isinstance(raw_doc, dict):
        raise ShimError("compose: top-level document must be a mapping", 64)

    if env_file is not None:
        env_path = (
            env_file if os.path.isabs(env_file) else os.path.join(os.getcwd(), env_file)
        )
        env = _load_env_file(env_path, required=True)
    else:
        env = _load_env_file(os.path.join(project_dir_resolved, ".env"), required=False)
    env.update(os.environ)  # shell environment overrides .env, like Docker
    doc = _interpolate(raw_doc, env)

    name = _resolve_project_name(project_name, doc, project_dir_resolved)
    return Project(name, doc, project_dir_resolved)


def _resolve_project_name(explicit: str | None, doc: dict[str, Any], directory: str) -> str:
    if explicit:
        return _sanitize_project_name(explicit)
    env_name = os.environ.get("COMPOSE_PROJECT_NAME")
    if env_name:
        return _sanitize_project_name(env_name)
    if doc.get("name"):
        return _sanitize_project_name(_as_str(doc["name"]))
    return _sanitize_project_name(os.path.basename(directory.rstrip("/")) or "default")


# ========================================================================== #
# Service -> `container run` translation
# ========================================================================== #


def _resolve_resource_name(
    project_name: str, key: str, spec: Any, *, kind: str
) -> tuple[str, bool]:
    """Return ``(resource_name, is_external)`` for a network or volume."""
    if spec is None:
        spec_dict: dict[str, Any] = {}
    elif isinstance(spec, dict):
        spec_dict = spec
    else:
        raise ShimError(f"compose: {kind} {key!r} must be a mapping", 64)

    custom_name = spec_dict.get("name")
    custom_name_str = _as_str(custom_name).strip() if custom_name is not None else ""

    if "external" in spec_dict:
        ext = spec_dict["external"]
        if isinstance(ext, dict):
            ext_name = (
                _as_str(ext.get("name")).strip() if ext.get("name") is not None else ""
            )
            return ext_name or custom_name_str or key, True
        if _as_bool(ext, field=f"{kind}s.{key}.external"):
            return custom_name_str or key, True

    if custom_name_str:
        return custom_name_str, False
    return f"{project_name}_{key}", False


def _validate_port_number(value: str, raw: Any, *, role: str) -> str:
    if not value:
        if role == "host":
            raise ShimError(
                f"compose: empty host port (random port assignment) is not supported: {raw!r}",
                64,
            )
        raise ShimError(f"compose: missing {role} port in {raw!r}", 64)
    if "-" in value:
        raise ShimError(
            f"compose: port ranges are not supported by Apple container: {raw!r}",
            64,
        )
    if not value.isdigit() or not (1 <= int(value) <= 65535):
        raise ShimError(f"compose: invalid {role} port {value!r} in {raw!r}", 64)
    return value


def _compose_port_to_publish(port: Any) -> str:
    """Translate a compose port entry (short or long syntax) into Apple `-p`.

    A bare container port (``"6379"``) or long-syntax port without ``published``
    is published to the identical host port, deterministically — Apple has no
    random-host-port mode. Empty host ports and port ranges fail with exit 64.
    """
    if isinstance(port, dict):
        allowed = {"target", "published", "host_ip", "protocol", "mode"}
        unknown = [str(k) for k in port if str(k) not in allowed]
        if unknown:
            raise ShimError(
                f"compose: unsupported port key(s): {', '.join(unknown)}",
                64,
            )
        mode = port.get("mode")
        if mode is not None:
            mode_str = _as_str(mode).strip()
            if mode_str == "ingress":
                raise ShimError(
                    "compose: port mode 'ingress' is not supported by Apple container",
                    64,
                )
            if mode_str not in ("host", ""):
                raise ShimError(
                    f"compose: unsupported port mode {mode_str!r}",
                    64,
                )
        raw_target = port.get("target")
        if raw_target is None or isinstance(raw_target, bool):
            raise ShimError(f"compose: port entry missing 'target': {port!r}", 64)
        target = _validate_port_number(
            _as_str(raw_target).strip(), port, role="container"
        )
        if "published" not in port or port["published"] is None:
            published = target
        else:
            if isinstance(port["published"], bool):
                raise ShimError(f"compose: invalid published port in {port!r}", 64)
            published = _validate_port_number(
                _as_str(port["published"]).strip(), port, role="host"
            )
        host_ip = (
            _as_str(port["host_ip"]).strip() if port.get("host_ip") is not None else ""
        )
        if not host_ip:
            host_ip = "0.0.0.0"
        elif "[" in host_ip or "]" in host_ip:
            if not (
                host_ip.startswith("[")
                and host_ip.endswith("]")
                and "[" not in host_ip[1:-1]
                and "]" not in host_ip[1:-1]
                and len(host_ip) > 2
            ):
                raise ShimError(
                    f"compose: invalid host_ip {host_ip!r} in {port!r}",
                    64,
                )
        elif ":" in host_ip:
            host_ip = f"[{host_ip}]"
        proto = ""
        if port.get("protocol") is not None:
            proto_raw = _as_str(port["protocol"]).strip().lower()
            if proto_raw:
                if proto_raw not in ("tcp", "udp"):
                    raise ShimError(
                        f"compose: unsupported port protocol {proto_raw!r} in {port!r}",
                        64,
                    )
                proto = f"/{proto_raw}"
        return f"{host_ip}:{published}:{target}{proto}"

    spec = _as_str(port).strip()
    if not spec:
        raise ShimError(f"compose: invalid empty port entry: {port!r}", 64)
    proto = ""
    if "/" in spec:
        spec, _, proto_raw = spec.partition("/")
        proto_raw = proto_raw.strip().lower()
        if proto_raw not in ("tcp", "udp"):
            raise ShimError(
                f"compose: unsupported port protocol {proto_raw!r} in {port!r}",
                64,
            )
        proto = f"/{proto_raw}"

    if spec.startswith("["):
        close = spec.find("]")
        if close == -1 or close + 1 >= len(spec) or spec[close + 1] != ":":
            raise ShimError(f"compose: invalid IPv6 port entry: {port!r}", 64)
        host_ip = spec[: close + 1]
        rest_parts = spec[close + 2 :].split(":")
        if len(rest_parts) != 2:
            raise ShimError(f"compose: invalid IPv6 port entry: {port!r}", 64)
        host_port, container_port = rest_parts
    else:
        parts = spec.split(":")
        if len(parts) == 1:
            host_ip = "0.0.0.0"
            container_port = parts[0]
            host_port = container_port
        elif len(parts) == 2:
            host_ip = "0.0.0.0"
            host_port, container_port = parts
        elif len(parts) == 3:
            host_ip, host_port, container_port = parts
            if not host_ip:
                host_ip = "0.0.0.0"
        else:
            raise ShimError(f"compose: invalid port syntax: {port!r}", 64)

    host_port = _validate_port_number(host_port, port, role="host")
    container_port = _validate_port_number(container_port, port, role="container")
    return f"{host_ip}:{host_port}:{container_port}{proto}"


def _ulimit_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool):
        raise ShimError(f"compose: invalid ulimit value for {field}: {value!r}", 64)
    if isinstance(value, int):
        if value < -1:
            raise ShimError(f"compose: invalid ulimit value for {field}: {value!r}", 64)
        return value
    if isinstance(value, str) and _INT_RE.fullmatch(value.strip()):
        parsed = int(value.strip())
        if parsed < -1:
            raise ShimError(f"compose: invalid ulimit value for {field}: {value!r}", 64)
        return parsed
    raise ShimError(f"compose: invalid ulimit value for {field}: {value!r}", 64)


def _translate_ulimits(raw: Any, *, service_name: str = "") -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [_as_str(item) for item in raw]
    if isinstance(raw, dict):
        out: list[str] = []
        for raw_name, val in raw.items():
            name = str(raw_name).strip()
            if not name:
                raise ShimError(
                    f"compose: service {service_name!r} has empty ulimit name",
                    64,
                )
            field = f"services.{service_name}.ulimits.{name}"
            if isinstance(val, dict):
                unknown = [str(k) for k in val if str(k) not in ("soft", "hard")]
                if unknown:
                    raise ShimError(
                        f"compose: unsupported ulimit key(s) in {field}: {', '.join(unknown)}",
                        64,
                    )
                if "soft" not in val or val["soft"] is None:
                    raise ShimError(
                        f"compose: ulimit {field} requires 'soft'",
                        64,
                    )
                soft = _ulimit_int(val["soft"], field=f"{field}.soft")
                if "hard" in val and val["hard"] is not None:
                    hard = _ulimit_int(val["hard"], field=f"{field}.hard")
                    out.append(f"{name}={soft}:{hard}")
                else:
                    out.append(f"{name}={soft}")
            else:
                limit = _ulimit_int(val, field=field)
                out.append(f"{name}={limit}")
        return out
    raise ShimError(
        f"compose: service {service_name!r} 'ulimits' must be a mapping or list",
        64,
    )


def _resolve_service_env(
    spec: dict[str, Any], project_dir: str, *, service_name: str = ""
) -> list[str]:
    """Merge ``env_file`` (in declaration order) with ``environment`` on top.

    ``environment:`` always overrides ``env_file:``. Each variable is emitted
    once in insertion order. ``{K: None}`` or bare ``["K"]`` inherits ``K``
    from ``os.environ`` via ``-e K`` (never ``K=``), while ``{K: ""}`` emits
    ``-e K=``.
    """
    merged: dict[str, str | None] = {}

    raw_env_files = spec.get("env_file")
    if raw_env_files is not None:
        entries = raw_env_files if isinstance(raw_env_files, list) else [raw_env_files]
        for entry in entries:
            if isinstance(entry, dict):
                unknown = [str(k) for k in entry if str(k) not in ("path", "required")]
                if unknown:
                    raise ShimError(
                        f"compose: service {service_name!r} unsupported env_file key(s): "
                        f"{', '.join(unknown)}",
                        64,
                    )
                path = _as_str(entry.get("path")).strip()
                if not path:
                    raise ShimError(
                        f"compose: service {service_name!r} env_file entry missing 'path'",
                        64,
                    )
                required = (
                    True
                    if "required" not in entry or entry["required"] is None
                    else _as_bool(
                        entry["required"],
                        field=f"services.{service_name}.env_file.required",
                    )
                )
            elif isinstance(entry, str):
                path = entry.strip()
                if not path:
                    raise ShimError(
                        f"compose: service {service_name!r} has empty env_file path",
                        64,
                    )
                required = True
            else:
                raise ShimError(
                    f"compose: service {service_name!r} invalid env_file entry: {entry!r}",
                    64,
                )
            resolved = (
                path if os.path.isabs(path) else os.path.join(project_dir, path)
            )
            for key, value in _load_env_file(resolved, required=required).items():
                merged[key] = value

    spec_env = spec.get("environment")
    if spec_env is not None:
        if isinstance(spec_env, dict):
            for raw_key, value in spec_env.items():
                key = str(raw_key)
                if value is None:
                    if key in os.environ:
                        merged[key] = None
                    elif key not in merged:
                        merged[key] = None
                else:
                    merged[key] = _as_str(value)
        elif isinstance(spec_env, list):
            for entry in spec_env:
                text = _as_str(entry)
                if "=" in text:
                    key, _, value = text.partition("=")
                    merged[key] = value
                else:
                    key = text
                    if key in os.environ:
                        merged[key] = None
                    elif key not in merged:
                        merged[key] = None
        else:
            raise ShimError(
                f"compose: service {service_name!r} 'environment' must be a mapping or list",
                64,
            )

    args: list[str] = []
    for key, value in merged.items():
        if value is None:
            if key in os.environ:
                args.extend(["-e", key])
        else:
            args.extend(["-e", f"{key}={value}"])
    return args


def _parse_volume_mode(mode_raw: str, raw: Any) -> bool:
    modes = [
        item.strip()
        for item in mode_raw.replace(",", ":").split(":")
        if item.strip()
    ]
    mode_set = set(modes)
    if "ro" in mode_set and "rw" in mode_set:
        raise ShimError(
            f"conflicting volume mount modes in {raw!r}: both ro and rw specified",
            64,
        )
    return "ro" in mode_set


def _classify_and_translate_volume(
    entry: Any,
    project: Project,
    ensured_volumes: set[str],
    *,
    warned: set[str] | None = None,
    service_name: str = "",
    provision: bool = True,
) -> tuple[list[str], str | None]:
    """Translate one compose volume entry into `container run` args.

    Returns ``(args, named_volume_key)`` where ``named_volume_key`` is the
    top-level volume key if this entry mounts a named volume, else None.
    """
    warned_set = warned if warned is not None else set()

    if isinstance(entry, dict):
        allowed = {
            "type",
            "source",
            "target",
            "read_only",
            "bind",
            "volume",
            "tmpfs",
            "consistency",
        }
        unknown = [str(k) for k in entry if str(k) not in allowed]
        if unknown:
            raise ShimError(
                f"compose: unsupported volume key(s): {', '.join(unknown)}",
                64,
            )
        vol_type = _as_str(entry.get("type")).strip().lower()
        target = _as_str(entry.get("target")).strip()
        if not target:
            raise ShimError(f"compose: volume entry missing target: {entry!r}", 64)
        read_only = (
            _as_bool(
                entry["read_only"],
                field=f"services.{service_name}.volumes.read_only",
            )
            if "read_only" in entry
            else False
        )
        if vol_type == "tmpfs":
            if entry.get("tmpfs") is not None:
                marker = f"{service_name}:volume.tmpfs_opts"
                if marker not in warned_set:
                    _warn(
                        f"service {service_name!r}: long-syntax tmpfs sub-options "
                        "ignored by Apple container"
                    )
                    warned_set.add(marker)
            if read_only:
                marker = f"{service_name}:volume.tmpfs_ro"
                if marker not in warned_set:
                    _warn(
                        f"service {service_name!r}: read_only on tmpfs mount "
                        "ignored by Apple container"
                    )
                    warned_set.add(marker)
            return ["--tmpfs", target], None
        if vol_type == "bind":
            source = _as_str(entry.get("source")).strip()
            if not source:
                raise ShimError(
                    f"compose: bind volume missing 'source': {entry!r}",
                    64,
                )
            for subkey in ("bind", "consistency"):
                if entry.get(subkey) is not None:
                    marker = f"{service_name}:volume.{subkey}"
                    if marker not in warned_set:
                        _warn(
                            f"service {service_name!r}: volume '{subkey}' sub-option "
                            "ignored by Apple container"
                        )
                        warned_set.add(marker)
            host = _resolve_host_path(source, project.directory)
            return _bind_mount_args(host, target, read_only, entry), None
        if vol_type == "volume":
            source = _as_str(entry.get("source")).strip()
            if not source:
                raise ShimError(
                    f"compose: anonymous volumes (missing 'source') are not supported: {entry!r}",
                    64,
                )
            for subkey in ("volume", "consistency"):
                if entry.get(subkey) is not None:
                    marker = f"{service_name}:volume.{subkey}"
                    if marker not in warned_set:
                        _warn(
                            f"service {service_name!r}: volume '{subkey}' sub-option "
                            "ignored by Apple container"
                        )
                        warned_set.add(marker)
            args = _named_volume_args(
                source,
                target,
                read_only,
                project,
                ensured_volumes,
                provision=provision,
            )
            return args, source
        raise ShimError(
            f"compose: unsupported volume type {vol_type!r} in {entry!r}",
            64,
        )

    text = _as_str(entry)
    parts = text.split(":")
    if len(parts) < 2:
        raise ShimError(f"compose: invalid volume entry: {text!r}", 64)
    source, target = parts[0], parts[1]
    if not source or not target:
        raise ShimError(f"compose: invalid volume entry: {text!r}", 64)
    mode = ":".join(parts[2:]) if len(parts) > 2 else ""
    readonly = _parse_volume_mode(mode, text)
    if _is_host_path(source):
        host = _resolve_host_path(source, project.directory)
        return _bind_mount_args(host, target, readonly, text), None
    args = _named_volume_args(
        source,
        target,
        readonly,
        project,
        ensured_volumes,
        provision=provision,
    )
    return args, source


def _resolve_host_path(source: str, project_dir: str) -> str:
    expanded = os.path.expanduser(source)
    if os.path.isabs(expanded):
        return expanded
    return os.path.normpath(os.path.join(project_dir, expanded))


def _bind_mount_args(
    host: str, target: str, readonly: bool, raw: Any
) -> list[str]:
    if not host or not target:
        raise ShimError(f"compose: invalid volume entry: {raw!r}", 64)
    if "," in host or "," in target:
        raise ShimError(
            f"Apple container --mount does not support commas in mount path: {raw!r}",
            64,
        )
    mount = f"type=bind,source={host},target={target}"
    if readonly:
        mount += ",readonly"
    return ["--mount", mount]


def _named_volume_args(
    source: str,
    target: str,
    readonly: bool,
    project: Project,
    ensured_volumes: set[str],
    *,
    provision: bool = True,
) -> list[str]:
    resource, _is_external = _resolve_resource_name(
        project.name, source, project.volumes.get(source), kind="volume"
    )
    if "," in resource or "," in target:
        raise ShimError(
            f"Apple container --mount does not support commas in mount path: "
            f"{resource}:{target}",
            64,
        )
    if provision and resource not in ensured_volumes:
        _ensure_named_volume(project, source)
        ensured_volumes.add(resource)
    mount = f"type=volume,source={resource},target={target}"
    if readonly:
        mount += ",readonly"
    return ["--mount", mount]


def _service_network_keys(service: Service) -> list[str]:
    if "networks" not in service.spec or service.spec["networks"] is None:
        return ["default"]
    declared = service.spec["networks"]
    if isinstance(declared, dict):
        return [str(key) for key in declared]
    if isinstance(declared, list):
        return [str(item) for item in declared]
    raise ShimError(
        f"compose: service {service.name!r} 'networks' must be a list or mapping",
        64,
    )


def _service_networks(service: Service, project: Project) -> list[str]:
    names = _service_network_keys(service)
    return [
        _resolve_resource_name(
            project.name, name, project.networks.get(name), kind="network"
        )[0]
        for name in names
    ]


def _translate_tmpfs(
    entries: list[Any], *, service_name: str, warned: set[str]
) -> list[str]:
    args: list[str] = []
    for entry in entries:
        raw_tmpfs = _as_str(entry)
        if ":" in raw_tmpfs:
            path = _tmpfs_path(raw_tmpfs)
            if not path:
                raise ShimError(
                    f"compose: service {service_name!r}: invalid tmpfs entry with empty path: {raw_tmpfs!r}",
                    64,
                )
            marker = f"{service_name}:tmpfs_options"
            if marker not in warned:
                _warn(
                    f"service {service_name!r}: tmpfs mount options ignored "
                    "by Apple container"
                )
                warned.add(marker)
            args.extend(["--tmpfs", path])
        else:
            if not raw_tmpfs.strip():
                raise ShimError(
                    f"compose: service {service_name!r}: empty tmpfs path",
                    64,
                )
            args.extend(["--tmpfs", raw_tmpfs])
    return args


def _validate_service_spec(
    service: Service,
    project: Project,
    *,
    no_build: bool,
    warned: set[str],
) -> list[str]:
    """Validate service configuration before mutating containers; return volume keys."""
    spec = service.spec
    if "read_only" in spec:
        _as_bool(spec["read_only"], field=f"services.{service.name}.read_only")
    if "init" in spec:
        _as_bool(spec["init"], field=f"services.{service.name}.init")
    if "tty" in spec:
        _as_bool(spec["tty"], field=f"services.{service.name}.tty")
    if "stdin_open" in spec:
        _as_bool(spec["stdin_open"], field=f"services.{service.name}.stdin_open")
    if spec.get(BOOT_HOSTS_KEY) is not None:
        _as_bool(
            spec[BOOT_HOSTS_KEY],
            field=f"services.{service.name}.{BOOT_HOSTS_KEY}",
        )
    if spec.get("entrypoint") is not None:
        _command_list(spec["entrypoint"])
    if spec.get("command") is not None:
        _command_list(spec["command"])
    if spec.get("shm_size") is not None:
        _normalize_memory(_as_str(spec["shm_size"]))
    cpus, memory = _resource_limits(spec)
    if cpus:
        _normalize_cpus(cpus)
    if memory:
        _normalize_memory(memory)
    _translate_ulimits(spec.get("ulimits"), service_name=service.name)
    _translate_tmpfs(_as_list(spec.get("tmpfs")), service_name=service.name, warned=warned)
    for port in _as_list(spec.get("ports")):
        _compose_port_to_publish(port)

    volume_keys: list[str] = []
    for volume in _as_list(spec.get("volumes")):
        _args, vol_key = _classify_and_translate_volume(
            volume,
            project,
            set(),
            warned=warned,
            service_name=service.name,
            provision=False,
        )
        if vol_key is not None and vol_key not in volume_keys:
            volume_keys.append(vol_key)

    if "build" in spec and not no_build:
        _build_args_for_service(service, project, "preflight", warned=warned)
    elif not _as_str(spec.get("image")):
        raise ShimError(
            f"compose: service {service.name!r} has neither 'image' nor 'build'",
            64,
        )
    return volume_keys


def _build_run_args(
    service: Service,
    project: Project,
    *,
    image: str,
    ensured_volumes: set[str],
    warned: set[str],
    boot_hosts: list[str] | None = None,
    resolved_env: list[str] | None = None,
) -> tuple[list[str], bool]:
    """Translate a service into `container run` args.

    Returns ``(args, wrapped)`` — ``wrapped`` is True when ``boot_hosts``
    lines were baked into a /bin/sh entrypoint prelude (see
    ``_boot_hosts_script``), so the caller can fall back to an unwrapped
    launch if the wrapped one fails to start.
    """
    spec = service.spec
    args: list[str] = ["-d"]

    container_name = service.container_name or f"{project.name}-{service.name}-1"
    args.extend(["--name", container_name])

    # Compose label schema — the entire stateless bookkeeping lives here.
    args.extend(["--label", f"{LABEL_PROJECT}={project.name}"])
    args.extend(["--label", f"{LABEL_SERVICE}={service.name}"])
    args.extend(["--label", f"{LABEL_NUMBER}=1"])
    args.extend(["--label", f"{LABEL_ONEOFF}=False"])
    user_labels = spec.get("labels")
    if isinstance(user_labels, dict):
        for key, value in user_labels.items():
            args.extend(["--label", f"{key}={_as_str(value)}"])
    elif isinstance(user_labels, list):
        for entry in user_labels:
            args.extend(["--label", _as_str(entry)])

    for net in _service_networks(service, project):
        args.extend(["--network", net])

    for dns in _as_list(spec.get("dns")):
        args.extend(["--dns", _as_str(dns)])
    for dns_search in _as_list(spec.get("dns_search")):
        args.extend(["--dns-search", _as_str(dns_search)])
    for dns_opt in _as_list(spec.get("dns_opt")):
        args.extend(["--dns-option", _as_str(dns_opt)])

    if spec.get("platform"):
        args.extend(["--platform", _as_str(spec["platform"])])
    if spec.get("user"):
        args.extend(["--user", _as_str(spec["user"])])
    if spec.get("working_dir"):
        args.extend(["-w", _as_str(spec["working_dir"])])
    if "read_only" in spec and _as_bool(
        spec["read_only"], field=f"services.{service.name}.read_only"
    ):
        args.append("--read-only")
    if "init" in spec and _as_bool(
        spec["init"], field=f"services.{service.name}.init"
    ):
        args.append("--init")
    if "tty" in spec and _as_bool(
        spec["tty"], field=f"services.{service.name}.tty"
    ):
        args.append("-t")
    if "stdin_open" in spec and _as_bool(
        spec["stdin_open"], field=f"services.{service.name}.stdin_open"
    ):
        args.append("-i")
    if spec.get("shm_size") is not None:
        args.extend(["--shm-size", _normalize_memory(_as_str(spec["shm_size"]))])

    for cap in _as_list(spec.get("cap_add")):
        args.extend(["--cap-add", _as_str(cap)])
    for cap in _as_list(spec.get("cap_drop")):
        args.extend(["--cap-drop", _as_str(cap)])
    for limit in _translate_ulimits(spec.get("ulimits"), service_name=service.name):
        args.extend(["--ulimit", limit])
    args.extend(
        _translate_tmpfs(_as_list(spec.get("tmpfs")), service_name=service.name, warned=warned)
    )

    cpus, memory = _resource_limits(spec)
    if cpus:
        args.extend(["--cpus", _normalize_cpus(cpus)])
    if memory:
        args.extend(["--memory", _normalize_memory(memory)])

    env_args = (
        resolved_env
        if resolved_env is not None
        else _resolve_service_env(spec, project.directory, service_name=service.name)
    )
    args.extend(env_args)

    for port in _as_list(spec.get("ports")):
        args.extend(["-p", _compose_port_to_publish(port)])

    for volume in _as_list(spec.get("volumes")):
        vol_args, _vol_key = _classify_and_translate_volume(
            volume,
            project,
            ensured_volumes,
            warned=warned,
            service_name=service.name,
        )
        args.extend(vol_args)

    _warn_unsupported(service, warned)

    # Compose entrypoint follows the same string-splitting rules as command.
    entrypoint = (
        _command_list(spec["entrypoint"]) if spec.get("entrypoint") is not None else None
    )
    command = _command_list(spec.get("command"))
    positional: list[str] = []
    wrapped = False
    if boot_hosts:
        argv = _boot_argv(service, image, entrypoint, command)
        if argv:
            args.extend(["--entrypoint", "/bin/sh"])
            positional = ["-c", _boot_hosts_script(boot_hosts), "sh", *argv]
            wrapped = True
        else:
            _warn(
                f"service {service.name!r}: could not resolve the image entrypoint — "
                "dependency names will be injected post-start only"
            )
    if not wrapped:
        if entrypoint:
            args.extend(["--entrypoint", entrypoint[0]])
            positional.extend(entrypoint[1:])
        if command:
            positional.extend(command)

    args.append(image)
    args.extend(positional)
    return args, wrapped


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _command_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [_as_str(item) for item in value]
    # Compose splits string commands with shell *lexical* rules — it does NOT
    # wrap them in `sh -c` (that's Dockerfile shell form, a different layer).
    # `command: --log-dir /data` must reach the image ENTRYPOINT as two args.
    try:
        return shlex.split(_as_str(value))
    except ValueError as exc:
        raise ShimError(f"compose: invalid shell command syntax: {exc}", 64)


def _resource_limits(spec: dict[str, Any]) -> tuple[str, str]:
    cpus = ""
    memory = ""
    deploy = spec.get("deploy")
    if isinstance(deploy, dict):
        limits = (
            (deploy.get("resources") or {}).get("limits")
            if isinstance(deploy.get("resources"), dict)
            else None
        )
        if isinstance(limits, dict):
            if limits.get("cpus"):
                cpus = _as_str(limits["cpus"])
            if limits.get("memory"):
                memory = _as_str(limits["memory"])
    if spec.get("cpus"):
        cpus = _as_str(spec["cpus"])
    if spec.get("mem_limit"):
        memory = _as_str(spec["mem_limit"])
    return cpus, memory


def _warn_project_unsupported(project: Project, warned: set[str]) -> None:
    for key, reason in UNSUPPORTED_TOP_LEVEL_KEYS.items():
        marker = f"project:{key}"
        if key in project.doc and marker not in warned:
            _warn(f"'{key}' ignored — {reason}")
            warned.add(marker)


def _is_replica_one(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str) and _INT_RE.fullmatch(value.strip()):
        return int(value.strip()) == 1
    return False


def _warn_unsupported(service: Service, warned: set[str]) -> None:
    for key, reason in UNSUPPORTED_SERVICE_KEYS.items():
        marker = f"{service.name}:{key}"
        if key in service.spec and marker not in warned:
            _warn(f"service {service.name!r}: '{key}' ignored — {reason}")
            warned.add(marker)
    deploy = service.spec.get("deploy")
    replicas_marker = f"{service.name}:deploy.replicas"
    if (
        isinstance(deploy, dict)
        and deploy.get("replicas") is not None
        and not _is_replica_one(deploy.get("replicas"))
        and replicas_marker not in warned
    ):
        _warn(
            f"service {service.name!r}: 'deploy.replicas' ignored — "
            "the shim supports one container per service"
        )
        warned.add(replicas_marker)
    networks = service.spec.get("networks")
    aliases_marker = f"{service.name}:network.aliases"
    if isinstance(networks, dict) and aliases_marker not in warned:
        if any(
            isinstance(config, dict) and config.get("aliases")
            for config in networks.values()
        ):
            _warn(
                f"service {service.name!r}: network aliases ignored — "
                "service-name discovery remains available"
            )
            warned.add(aliases_marker)
    depends_on = service.spec.get("depends_on")
    condition_marker = f"{service.name}:depends_on.condition"
    if isinstance(depends_on, dict) and condition_marker not in warned:
        if any(
            isinstance(config, dict)
            and config.get("condition") not in (None, "service_started")
            for config in depends_on.values()
        ):
            _warn(
                f"service {service.name!r}: depends_on conditions ignored — "
                "dependency order is preserved without health gating"
            )
            warned.add(condition_marker)


# ========================================================================== #
# Apple-store queries (the only place project state is read from)
# ========================================================================== #


def _project_containers(project: str) -> list[dict[str, Any]]:
    code, rows, err = _load_container_rows(all_containers=True)
    if code != 0:
        raise ShimError(err.strip() or "compose: could not list containers", code)
    members = [
        row for row in rows if (row.get("labels") or {}).get(LABEL_PROJECT) == project
    ]
    members.sort(key=lambda r: (r.get("labels") or {}).get(LABEL_SERVICE, ""))
    return members


def _ordered_project_containers(
    project_name: str,
    *,
    definition: Project | None,
    only: list[str],
    reverse: bool = False,
    allow_missing: bool = False,
) -> list[dict[str, Any]]:
    """Return one labeled container per service in a deterministic order.

    A compose file supplies dependency order when one is available. Label-only
    operation remains deterministic without it by sorting service names. Scale
    is deliberately out of scope, so duplicate service rows or a container
    number other than 1 fail instead of being selected arbitrarily.
    """
    by_service: dict[str, dict[str, Any]] = {}
    for row in _project_containers(project_name):
        labels = row.get("labels") or {}
        service = labels.get(LABEL_SERVICE)
        number = labels.get(LABEL_NUMBER)
        if not service:
            raise ShimError(
                f"compose: project container {row.get('name') or row.get('id')} "
                f"is missing {LABEL_SERVICE}",
                64,
            )
        if number not in (None, "1") or service in by_service:
            raise ShimError(
                f"compose: service {service!r} has multiple containers; "
                "scaling is not supported",
                64,
            )
        by_service[service] = row

    if only:
        missing = [service for service in only if service not in by_service]
        if missing and not allow_missing:
            raise ShimError(
                f"compose: no container found for service(s): {', '.join(missing)}",
                1,
            )
        selected = {service for service in only if service in by_service}
    else:
        selected = set(by_service)

    names: list[str] = []
    if definition is not None:
        names.extend(
            service.name
            for service in definition.topo_sorted()
            if service.name in selected
        )
    names.extend(sorted(selected - set(names)))
    if reverse:
        names.reverse()
    return [by_service[name] for name in names]


def _container_ident(row: dict[str, Any]) -> str:
    ident = row.get("id") or row.get("name")
    if not ident:
        raise ShimError("compose: project container has no usable identity", 64)
    return str(ident)


def refresh_hosts_for_started_containers(idents: list[str]) -> None:
    """Refresh service discovery for projects containing started containers.

    Bare lifecycle commands have no compose file, so reconstruct the affected
    projects exclusively from Docker Compose labels already stored by Apple.
    Current network attachments remain the source of truth for every injected
    address; no shim-owned state is read or written.
    """
    if not idents:
        return
    code, rows, err = _load_container_rows(all_containers=True)
    if code != 0:
        raise ShimError(err.strip() or "compose: could not list containers", code)

    def matches(row: dict[str, Any], ident: str) -> bool:
        if str(row.get("name") or "") == ident:
            return True
        return any(
            str(value).startswith(ident)
            for value in (row.get("id"), row.get("apple_id"))
            if value
        )

    affected = {
        str((row.get("labels") or {}).get(LABEL_PROJECT))
        for row in rows
        if any(matches(row, ident) for ident in idents)
        and (row.get("labels") or {}).get(LABEL_PROJECT)
    }
    for project_name in sorted(affected):
        services: dict[str, dict[str, str]] = {}
        for row in rows:
            labels = row.get("labels") or {}
            if labels.get(LABEL_PROJECT) != project_name:
                continue
            service = labels.get(LABEL_SERVICE)
            number = labels.get(LABEL_NUMBER)
            name = row.get("name") or row.get("id")
            if not service or not name:
                raise ShimError(
                    f"compose: project container {name or '<unknown>'} is missing "
                    f"{LABEL_SERVICE}",
                    64,
                )
            if number not in (None, "1") or service in services:
                raise ShimError(
                    f"compose: service {service!r} has multiple containers; "
                    "scaling is not supported",
                    64,
                )
            services[str(service)] = {"container_name": str(name)}
        project = Project(project_name, {"services": services}, os.getcwd())
        # Freshly started containers can take a beat to publish network info.
        net_info: dict[str, list[NetworkAttachment]] = {}
        started_names = {
            str(row.get("name") or row.get("id"))
            for row in rows
            if (row.get("labels") or {}).get(LABEL_PROJECT) == project_name
            and any(matches(row, ident) for ident in idents)
        }
        for name in sorted(started_names):
            networks = _container_networks(name)
            if not networks:
                for _ in range(3):
                    time.sleep(0.3)
                    networks = _container_networks(name)
                    if networks:
                        break
            net_info[name] = networks
        _inject_etc_hosts(project, project.topo_sorted(), net_info)


def _all_projects() -> dict[str, list[dict[str, Any]]]:
    code, rows, err = _load_container_rows(all_containers=True)
    if code != 0:
        raise ShimError(err.strip() or "compose: could not list containers", code)
    projects: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        name = (row.get("labels") or {}).get(LABEL_PROJECT)
        if name:
            projects.setdefault(name, []).append(row)
    return projects


def _load_labeled_resources(family: str, project: str) -> list[str]:
    """Return names of `network`/`volume` resources owned by ``project``."""
    result = _run_container_capture([family, "list", "--format", "json"])
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    owned: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        config = (
            item.get("configuration")
            if isinstance(item.get("configuration"), dict)
            else item
        )
        labels = config.get("labels") if isinstance(config, dict) else None
        name = (
            (config.get("name") if isinstance(config, dict) else None)
            or item.get("id")
        )
        if isinstance(labels, dict) and labels.get(LABEL_PROJECT) == project and name:
            owned.append(str(name))
    return owned


NetworkAttachment = tuple[str, str, Optional[str]]  # (network, ipv4, gateway)


def _container_networks(name: str) -> list[NetworkAttachment]:
    """Return all IPv4 network attachments for a container, in runtime order.

    Apple `container inspect` reports addresses under ``status.networks[]``.
    The order matters: the first network supplies the container's DNS/gateway,
    while later networks may still be the right service-to-service path. Keep
    every attachment so /etc/hosts injection can pick an address on a network
    shared by the target container and each peer.
    """
    item = _inspect_container_item(name)
    if item is None:
        return []
    networks = (item.get("status") or {}).get("networks") or []
    if not isinstance(networks, list):
        return []
    attachments: list[NetworkAttachment] = []
    for net in networks:
        if not isinstance(net, dict):
            continue
        network = net.get("network")
        addr = net.get("ipv4Address")
        if not network or not addr:
            continue
        ip = _without_cidr(addr)
        if not ip:
            continue
        gateway = net.get("ipv4Gateway")
        gw = _without_cidr(gateway) if gateway else None
        attachments.append((str(network), ip, gw or None))
    return attachments


# ========================================================================== #
# Resource provisioning
# ========================================================================== #


def _resource_label_args(spec: dict[str, Any], project_name: str, *, kind: str, key: str) -> list[str]:
    args = ["--label", f"{LABEL_PROJECT}={project_name}"]
    raw_labels = spec.get("labels")
    if raw_labels is None:
        return args
    if isinstance(raw_labels, dict):
        for k, v in raw_labels.items():
            args.extend(["--label", f"{k}={_as_str(v)}"])
        return args
    if isinstance(raw_labels, list):
        for entry in raw_labels:
            args.extend(["--label", _as_str(entry)])
        return args
    raise ShimError(
        f"compose: {kind} {key!r} 'labels' must be a mapping or list",
        64,
    )


def _check_external_network(project: Project, network: str) -> None:
    spec = project.networks.get(network)
    resource, is_external = _resolve_resource_name(
        project.name, network, spec, kind="network"
    )
    if not is_external:
        return
    existing = _run_container_capture(["network", "inspect", resource])
    if existing.returncode != 0:
        raise ShimError(
            f"compose: external network {resource!r} not found",
            1,
        )


def _check_external_volume(project: Project, volume_key: str) -> None:
    spec = project.volumes.get(volume_key)
    resource, is_external = _resolve_resource_name(
        project.name, volume_key, spec, kind="volume"
    )
    if not is_external:
        return
    existing = _run_container_capture(["volume", "inspect", resource])
    if existing.returncode != 0:
        raise ShimError(
            f"compose: external volume {resource!r} not found",
            1,
        )


def _ensure_network(project: Project, network: str) -> None:
    spec = project.networks.get(network)
    spec_dict = spec if isinstance(spec, dict) else {}
    resource, is_external = _resolve_resource_name(
        project.name, network, spec, kind="network"
    )
    existing = _run_container_capture(["network", "inspect", resource])
    if is_external:
        if existing.returncode != 0:
            raise ShimError(
                f"compose: external network {resource!r} not found",
                1,
            )
        return
    if existing.returncode == 0:
        return
    args = [
        "network",
        "create",
        *_resource_label_args(spec_dict, project.name, kind="network", key=network),
    ]
    if "internal" in spec_dict and _as_bool(
        spec_dict["internal"], field=f"networks.{network}.internal"
    ):
        args.append("--internal")
    args.append(resource)
    result = _run_container_capture(args)
    if result.returncode != 0:
        raise ShimError(
            f"compose: failed to create network {resource}: "
            f"{(result.stderr or result.stdout).strip()}",
            result.returncode,
        )


def _ensure_named_volume(project: Project, volume_key: str) -> str:
    spec = project.volumes.get(volume_key)
    spec_dict = spec if isinstance(spec, dict) else {}
    resource, is_external = _resolve_resource_name(
        project.name, volume_key, spec, kind="volume"
    )
    existing = _run_container_capture(["volume", "inspect", resource])
    if is_external:
        if existing.returncode != 0:
            raise ShimError(
                f"compose: external volume {resource!r} not found",
                1,
            )
        return resource
    if existing.returncode == 0:
        return resource
    args = [
        "volume",
        "create",
        *_resource_label_args(spec_dict, project.name, kind="volume", key=volume_key),
        resource,
    ]
    result = _run_container_capture(args)
    if result.returncode != 0:
        raise ShimError(
            f"compose: failed to create volume {resource}: "
            f"{(result.stderr or result.stdout).strip()}",
            result.returncode,
        )
    return resource


# ========================================================================== #
# Service discovery via each container's own /etc/hosts
# ========================================================================== #


# Docker Desktop auto-publishes these names (both -> the host) into every
# container's /etc/hosts on macOS/Windows. Apple `container` does not, and has
# no `--add-host` flag, so we reproduce it via the same per-container injection.
_HOST_ALIASES = "host.docker.internal gateway.docker.internal"


def _cp_hosts_fallback(name: str, lines: list[str], managed: list[str]) -> bool:
    """Inject hosts lines via `container cp` when the image has no shell.

    `container cp` rides the guest agent, so it works on running distroless
    containers where `exec sh` cannot (e.g. cloudflare/cloudflared). Copy the
    container's /etc/hosts out, drop lines mentioning any ``managed`` name
    (same replace-not-append semantics as the exec path), append the fresh
    ``lines``, copy it back. Only suitable post-start — but a shell-less image
    can't take the boot-time wrapper either, so this is its one injection
    path. Returns True on success.
    """
    with tempfile.TemporaryDirectory() as tmp:
        local = os.path.join(tmp, "hosts")
        if _run_container_capture(["cp", f"{name}:/etc/hosts", local]).returncode != 0:
            return False
        try:
            with open(local, encoding="utf-8") as fh:
                current = fh.read().splitlines()
        except OSError:
            return False
        managed_words = set(managed)
        kept = [line for line in current if not (set(line.split()) & managed_words)]
        with open(local, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept + lines) + "\n")
        return (
            _run_container_capture(["cp", local, f"{name}:/etc/hosts"]).returncode == 0
        )


def _select_shared_attachment(
    target_network_order: list[str], peer_networks: list[NetworkAttachment]
) -> tuple[str | None, str | None]:
    """Return ``(peer_ip, peer_gateway)`` on the first network shared by target.

    Docker's embedded DNS only resolves service names on networks shared by
    the caller and callee. Apple `container` has no embedded DNS, so the shim's
    /etc/hosts entries must follow the same rule. This is especially important
    for a service attached to ``[egress, private]``: its first address can reach
    the Internet, but a private-only peer must resolve it to the private address.
    """
    by_network = {network: (ip, gateway) for network, ip, gateway in peer_networks}
    for network in target_network_order:
        hit = by_network.get(network)
        if hit:
            return hit
    return None, None


def _boot_hosts_lines(
    service: Service,
    project: Project,
    nets_by_service: dict[str, list[NetworkAttachment]],
) -> list[str]:
    """/etc/hosts lines a dependent service needs before its entrypoint runs.

    Dependencies started earlier in this `up` are in ``nets_by_service``; a
    dependency excluded by a partial `up <service>` may still be running from
    a previous `up`, so fall back to inspecting it live. Services without
    ``depends_on`` return [] — for them post-start injection is the whole
    story, as before.
    """
    if not service.depends_on:
        return []
    if service.spec.get(BOOT_HOSTS_KEY) is not None and not _as_bool(
        service.spec[BOOT_HOSTS_KEY],
        field=f"services.{service.name}.{BOOT_HOSTS_KEY}",
    ):
        return []
    target_networks = _service_networks(service, project)
    lines: list[str] = []
    gateway: str | None = None
    for dep in dict.fromkeys(service.depends_on):
        dep_networks = nets_by_service.get(dep)
        if dep_networks is None:
            dep_service = project.services.get(dep)
            if dep_service is None:
                continue  # depends_on a service not defined here — ignore, like Docker
            dep_name = dep_service.container_name or f"{project.name}-{dep}-1"
            dep_networks = _container_networks(dep_name)
        ip, dep_gateway = _select_shared_attachment(target_networks, dep_networks)
        gateway = gateway or dep_gateway
        if ip:
            lines.append(f"{ip} {dep}")
        else:
            _warn(
                f"service {service.name!r}: dependency {dep!r} has no shared "
                "address yet — "
                f"{dep!r} will only resolve after post-start injection"
            )
    if lines and gateway:
        lines.append(f"{gateway} {_HOST_ALIASES}")
    return lines


_BOOT_HOSTS_SENTINEL = "/etc/.docker-for-apple-container-boot-hosts"


def _boot_hosts_script(lines: list[str]) -> str:
    """A /bin/sh prelude: write ``lines`` into /etc/hosts once on initial boot.

    The real argv rides in as ``"$@"`` so it never needs quoting into the
    script. Because Apple ``container`` regenerates /etc/hosts and can reassign
    peer IPs on stop/start or restart while keeping the container's rootfs, a
    container-local sentinel ensures the baked creation-time IPs only apply on
    the first boot; subsequent starts rely on post-start host refresh instead
    of injecting stale or reassigned peer addresses.
    """
    entries = " ".join(shlex.quote(line) for line in lines)
    sentinel = shlex.quote(_BOOT_HOSTS_SENTINEL)
    return (
        f"if [ ! -e {sentinel} ]; then "
        "{ for l in " + entries + "; do "
        'grep -qxF "$l" /etc/hosts || printf \'%s\\n\' "$l" >> /etc/hosts; '
        f"done; : > {sentinel}; "
        "} 2>/dev/null || true; "
        'fi; exec "$@"'
    )


def _boot_argv(
    service: Service, image: str, entrypoint: list[str] | None, command: list[str]
) -> list[str] | None:
    """The exact argv the container would run unwrapped, or None if unknowable.

    Mirrors Docker precedence: a compose ``entrypoint:`` override also
    discards the image CMD; otherwise image ENTRYPOINT + (compose command,
    or the image CMD when no command is given).
    """
    if entrypoint is not None:
        return (entrypoint + command) or None
    platform_hint = (
        _as_str(service.spec["platform"]) if service.spec.get("platform") else None
    )
    defaults = _image_default_argv(image, platform_hint)
    if defaults is None:
        return None
    image_entrypoint, image_cmd = defaults
    return (image_entrypoint + (command or image_cmd)) or None


def _image_default_argv(
    image: str, platform_hint: str | None
) -> tuple[list[str], list[str]] | None:
    """(ENTRYPOINT, CMD) from the image config, or None if not inspectable.

    `container image inspect` returns one entry per platform variant; pick
    the one matching the requested platform (or the host architecture).
    """
    result = _run_container_capture(["image", "inspect", image])
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    item = data[0] if isinstance(data, list) and len(data) == 1 else None
    if not isinstance(item, dict):
        return None
    try:
        chosen = _select_image_variant(item, platform_hint)
    except ShimError:
        return None
    if not chosen:
        return None
    config = (chosen.get("config") or {}).get("config") or {}
    if not isinstance(config, dict):
        return None
    image_entrypoint = config.get("Entrypoint") or []
    image_cmd = config.get("Cmd") or []
    if not isinstance(image_entrypoint, list) or not isinstance(image_cmd, list):
        return None
    return [_as_str(x) for x in image_entrypoint], [_as_str(x) for x in image_cmd]


def _inject_etc_hosts(
    project: Project,
    services: list[Service],
    net_info: dict[str, list[NetworkAttachment]] | None = None,
) -> None:
    """Populate each container's own /etc/hosts with peer + host-gateway names.

    Two things are injected per container, via `container exec`:

    1. **Peer service names** (``<ip> <service>``) so services resolve each
       other by name — only meaningful when the project has >=2 services. When
       services have multiple networks, each receiver gets the peer address on
       a network they actually share, mirroring Docker's embedded DNS.
    2. **``host.docker.internal`` / ``gateway.docker.internal``** -> the
       container's first-network gateway, which on Apple `container` *is* the
       macOS host. This mirrors Docker Desktop, so images that dial the host by
       that name (a very common Docker-on-Mac assumption) work unchanged.
       Injected even for single-service projects.

    All writes land in **each container's ephemeral /etc/hosts**, discarded on
    removal — the macOS host's /etc/hosts is never read or written. Managed
    names are **replaced, not appended**: a partial ``up <service>`` gives the
    recreated container a new IP, and the resolver takes the *first* matching
    line, so stale entries in its peers must be dropped, not shadowed. If the
    `exec` fails (no shell in the image), a `container cp` rewrite is tried;
    a container that is not running (partial up) is skipped silently.

    Callers must pass the **whole project's services** — peer names come from
    every running container, not just the ones a partial `up` touched.
    ``net_info`` carries addresses already inspected by the caller (keyed by
    container name); anything missing is inspected here.
    """
    info: dict[str, list[NetworkAttachment]] = dict(net_info or {})
    named: list[tuple[Service, str]] = []
    for service in services:
        name = service.container_name or f"{project.name}-{service.name}-1"
        if name not in info:
            info[name] = _container_networks(name)
        named.append((service, name))

    for service, name in named:
        networks = info[name]
        if not networks:
            continue  # not running — nothing to write into
        target_networks = [network for network, _ip, _gateway in networks]
        gateway = networks[0][2]
        lines: list[str] = []
        if len(named) >= 2:
            for peer_service, peer_name in named:
                peer_ip, _peer_gateway = _select_shared_attachment(
                    target_networks, info.get(peer_name, [])
                )
                if peer_ip:
                    lines.append(f"{peer_ip} {peer_service.name}")
        if gateway:
            lines.append(f"{gateway} {_HOST_ALIASES}")
        if not lines:
            continue
        managed = (
            [svc.name for svc, _name in named] if len(named) >= 2 else []
        ) + _HOST_ALIASES.split()
        pattern = (
            "(^|[[:space:]])("
            + "|".join(re.escape(word) for word in managed)
            + ")([[:space:]]|$)"
        )
        # Rewrite: strip every line mentioning a managed name, append fresh
        # ones. grep -v exiting 1 (nothing left) is fine, while exit >1 aborts
        # before /etc/hosts is touched. Preserve the write exit code across
        # cleanup so permission/read-only failures trigger the cp fallback.
        appends = "".join(
            f'printf \'%s\\n\' {shlex.quote(line)} >> "$tmp" || {{ rc=$?; rm -f "$tmp"; exit "$rc"; }}; '
            for line in lines
        )
        script = (
            'tmp="$(mktemp)" || exit 1; '
            f'grep -vE {shlex.quote(pattern)} /etc/hosts > "$tmp"; '
            'rc=$?; '
            'if [ "$rc" -gt 1 ]; then rm -f "$tmp"; exit "$rc"; fi; '
            + appends
            + 'cat "$tmp" > /etc/hosts; rc=$?; rm -f "$tmp"; exit "$rc"'
        )
        result = _run_container_capture(
            ["exec", "--user", "0", name, "sh", "-c", script]
        )
        if result.returncode != 0 and not _cp_hosts_fallback(name, lines, managed):
            _warn(
                f"could not write /etc/hosts in {name} (no shell in image, or "
                "container exited before injection) — service/host-gateway "
                "names may be unavailable there"
            )


# ========================================================================== #
# Direct runtime lifecycle helpers (no circular import with cli.py)
# ========================================================================== #


def _stop_containers(ids: list[str], *, timeout: str | None = None) -> int:
    rc = 0
    for ident in ids:
        args = ["stop"]
        if timeout is not None:
            args.extend(["--time", timeout])
        args.append(ident)
        result = _run_container_capture(args)
        if result.returncode != 0:
            _print_completed(result)
            rc = result.returncode
            continue
        sys.stdout.write(result.stdout or f"{ident}\n")
    return rc


def _start_containers(ids: list[str], *, operation: str = "start") -> int:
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
    if started:
        try:
            refresh_hosts_for_started_containers(started)
        except ShimError as exc:
            print(
                f"docker-for-apple-container: {operation} completed, but compose "
                f"service discovery refresh failed: {exc}",
                file=sys.stderr,
            )
    return rc


def _rm_containers_by_id(ids: list[str], *, force: bool = False) -> int:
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


# ========================================================================== #
# Verbs
# ========================================================================== #


def _remove_containers(rows: list[dict[str, Any]]) -> int:
    rc = 0
    for row in rows:
        ident = row.get("id") or row.get("name")
        if not ident:
            continue
        stop = _run_container_capture(["stop", ident])
        if stop.returncode != 0 and row.get("state") == "running":
            sys.stderr.write(stop.stderr or stop.stdout)
            rc = stop.returncode
        remove = _run_container_capture(["rm", ident])
        if remove.returncode != 0:
            sys.stderr.write(remove.stderr or remove.stdout)
            rc = remove.returncode
        else:
            print(f"Removed {row.get('name') or ident}")
    return rc


def cmd_up(
    project: Project, *, detach: bool, build: bool, only: list[str], no_build: bool
) -> int:
    services = _selected_services(project, only)
    warned: set[str] = set()
    _warn_project_unsupported(project, warned)

    # Preflight: validate specs, resolve env files, verify external resources,
    # and build images BEFORE removing any existing containers.
    referenced_networks: list[str] = []
    seen_networks: set[str] = set()
    referenced_volumes: list[str] = []
    seen_volumes: set[str] = set()
    resolved_envs: dict[str, list[str]] = {}
    for service in services:
        for net_key in _service_network_keys(service):
            if net_key not in seen_networks:
                seen_networks.add(net_key)
                referenced_networks.append(net_key)
        resolved_envs[service.name] = _resolve_service_env(
            service.spec, project.directory, service_name=service.name
        )
        for vol_key in _validate_service_spec(
            service, project, no_build=no_build, warned=warned
        ):
            if vol_key not in seen_volumes:
                seen_volumes.add(vol_key)
                referenced_volumes.append(vol_key)

    for net_key in referenced_networks:
        _check_external_network(project, net_key)
    for vol_key in referenced_volumes:
        _check_external_volume(project, vol_key)

    images: dict[str, str] = {}
    for service in services:
        images[service.name] = _resolve_image(
            service, project, build=build, no_build=no_build, warned=warned
        )

    # Provision only referenced networks (no unused {project}_default) and
    # referenced named volumes.
    for net_key in referenced_networks:
        _ensure_network(project, net_key)
    ensured_volumes: set[str] = set()
    for vol_key in referenced_volumes:
        resource = _ensure_named_volume(project, vol_key)
        ensured_volumes.add(resource)

    # Idempotent: clear this project's previous containers in reverse dependency
    # order before recreating.
    existing = _ordered_project_containers(
        project.name,
        definition=project,
        only=only,
        reverse=True,
        allow_missing=True,
    )
    if existing:
        rm_rc = _remove_containers(existing)
        if rm_rc != 0:
            return rm_rc

    started: list[Service] = []
    net_info: dict[str, list[NetworkAttachment]] = {}
    nets_by_service: dict[str, list[NetworkAttachment]] = {}
    depended_on = {dep for svc in services for dep in svc.depends_on}
    for service in services:
        image = images[service.name]
        boot_hosts = _boot_hosts_lines(service, project, nets_by_service)
        run_args, wrapped = _build_run_args(
            service,
            project,
            image=image,
            ensured_volumes=ensured_volumes,
            warned=warned,
            boot_hosts=boot_hosts,
            resolved_env=resolved_envs[service.name],
        )
        name = service.container_name or f"{project.name}-{service.name}-1"
        print(f"Creating {name} ...")
        result = _run_container_capture(["run", *run_args])
        if result.returncode != 0 and wrapped:
            # Most likely no /bin/sh in the image — relaunch unwrapped and
            # leave name resolution to post-start injection, as before.
            _warn(
                f"service {service.name!r}: boot-time hosts wrapper failed to "
                "start — retrying without it"
            )
            _run_container_capture(["rm", name])
            run_args, _ = _build_run_args(
                service,
                project,
                image=image,
                ensured_volumes=ensured_volumes,
                warned=warned,
                resolved_env=resolved_envs[service.name],
            )
            result = _run_container_capture(["run", *run_args])
        if result.returncode != 0:
            sys.stderr.write(result.stderr or result.stdout)
            return result.returncode
        started.append(service)
        # Learn this container's address now so later dependents can bake it
        # into their boot-time /etc/hosts (retry briefly — the address can lag
        # `run` returning by a beat, and a dependent needs it).
        networks = _container_networks(name)
        if not networks and service.name in depended_on:
            for _ in range(3):
                time.sleep(0.3)
                networks = _container_networks(name)
                if networks:
                    break
        net_info[name] = networks
        if networks:
            nets_by_service[service.name] = networks

    # Whole project, not just `started`: a partial `up <svc>` must give the
    # fresh container ALL peer names, and rewrite the recreated service's new
    # address into every already-running peer.
    _inject_etc_hosts(project, project.topo_sorted(), net_info)

    if detach:
        return 0
    # Foreground: stream the logs of every started service until interrupted.
    return _stream_logs(project, started, follow=True)


def cmd_down(
    project_name: str,
    *,
    definition: Project | None = None,
    remove_volumes: bool,
    only: list[str],
) -> int:
    if definition is not None and only:
        missing = [svc for svc in only if svc not in definition.services]
        if missing:
            raise ShimError(
                f"compose: no such service(s): {', '.join(missing)}",
                1,
            )
    rows = _ordered_project_containers(
        project_name,
        definition=definition,
        only=only,
        reverse=True,
        allow_missing=(definition is not None),
    )
    if not rows and not only:
        _warn(f"no containers found for project {project_name!r}")
    rc = _remove_containers(rows)

    if only:
        return rc  # partial down never tears down shared infrastructure

    external_networks: set[str] = set()
    external_volumes: set[str] = set()
    if definition is not None:
        for net_key, net_spec in definition.networks.items():
            resource, is_external = _resolve_resource_name(
                definition.name, net_key, net_spec, kind="network"
            )
            if is_external:
                external_networks.add(resource)
        for vol_key, vol_spec in definition.volumes.items():
            resource, is_external = _resolve_resource_name(
                definition.name, vol_key, vol_spec, kind="volume"
            )
            if is_external:
                external_volumes.add(resource)

    for network in _load_labeled_resources("network", project_name):
        if network in external_networks:
            continue
        result = _run_container_capture(["network", "rm", network])
        if result.returncode == 0:
            print(f"Removed network {network}")
        else:
            sys.stderr.write(result.stderr or result.stdout)
            rc = rc or result.returncode

    if remove_volumes:
        for volume in _load_labeled_resources("volume", project_name):
            if volume in external_volumes:
                continue
            result = _run_container_capture(["volume", "rm", volume])
            if result.returncode == 0:
                print(f"Removed volume {volume}")
            else:
                sys.stderr.write(result.stderr or result.stdout)
                rc = rc or result.returncode
    return rc


def cmd_ps(project_name: str, *, quiet: bool, show_all: bool) -> int:
    rows = _project_containers(project_name)
    if not show_all:
        rows = [r for r in rows if r.get("state") == "running"]
    if quiet:
        for row in rows:
            print(row.get("id", ""))
        return 0
    print("NAME\tIMAGE\tSTATE\tSERVICE")
    for row in rows:
        service = (row.get("labels") or {}).get(LABEL_SERVICE, "")
        print(
            f"{row.get('name', '')}\t{row.get('image', '')}\t{row.get('state', '')}\t{service}"
        )
    return 0


def cmd_logs(project_name: str, *, follow: bool, only: list[str]) -> int:
    rows = _ordered_project_containers(
        project_name,
        definition=None,
        only=only,
    )
    if not rows:
        return _die(f"compose: no running containers for project {project_name!r}", 1)
    services = [
        _Stub((row.get("labels") or {}).get(LABEL_SERVICE, ""), row.get("name", ""))
        for row in rows
    ]
    return _stream_logs(None, services, follow=follow)


def cmd_ls() -> int:
    projects = _all_projects()
    print("NAME\tSTATUS")
    for name in sorted(projects):
        rows = projects[name]
        running = sum(1 for row in rows if row.get("state") == "running")
        print(f"{name}\trunning({running})")
    return 0


def cmd_config(project: Project) -> int:
    services = {svc.name: svc.spec for svc in project.topo_sorted()}
    rendered = {
        "name": project.name,
        "services": services,
        "networks": project.networks,
        "volumes": project.volumes,
    }
    print(json.dumps(rendered, indent=2, default=_as_str))
    return 0


def cmd_build(project: Project, *, only: list[str]) -> int:
    services = _selected_services(project, only)
    warned: set[str] = set()
    built = 0
    for service in services:
        if "build" not in service.spec:
            continue
        image = _resolve_image(
            service, project, build=True, no_build=False, warned=warned
        )
        print(f"Built {image} for service {service.name}")
        built += 1
    if built == 0:
        _warn("no services with a 'build:' section")
    return 0


def _selected_services(project: Project, only: list[str]) -> list[Service]:
    services = project.topo_sorted()
    if not only:
        return services
    missing = [name for name in only if name not in project.services]
    if missing:
        raise ShimError(
            f"compose: no such service(s): {', '.join(missing)}",
            1,
        )
    wanted = set(only)
    return [service for service in services if service.name in wanted]


def cmd_pull(project: Project, *, only: list[str]) -> int:
    rc = 0
    for service in _selected_services(project, only):
        image = _as_str(service.spec.get("image"))
        if not image:
            _warn(f"service {service.name!r} has no image to pull")
            continue
        result = _run_container_passthrough(["image", "pull", image])
        if result != 0:
            rc = result
    return rc


def cmd_start(
    project_name: str, *, definition: Project | None, only: list[str]
) -> int:
    rows = _ordered_project_containers(
        project_name,
        definition=definition,
        only=only,
    )
    ids = [_container_ident(row) for row in rows if row.get("state") != "running"]
    return _start_containers(ids, operation="start") if ids else 0


def cmd_stop(
    project_name: str,
    *,
    definition: Project | None,
    only: list[str],
    timeout: str | None,
) -> int:
    rows = _ordered_project_containers(
        project_name,
        definition=definition,
        only=only,
        reverse=True,
    )
    ids = [_container_ident(row) for row in rows if row.get("state") == "running"]
    if not ids:
        return 0
    return _stop_containers(ids, timeout=timeout)


def cmd_restart(
    project_name: str,
    *,
    definition: Project | None,
    only: list[str],
    timeout: str | None,
) -> int:
    forward = _ordered_project_containers(
        project_name,
        definition=definition,
        only=only,
    )
    reverse = list(reversed(forward))
    running = [
        _container_ident(row) for row in reverse if row.get("state") == "running"
    ]
    if running:
        rc = _stop_containers(running, timeout=timeout)
        if rc != 0:
            return rc
    ids = [_container_ident(row) for row in forward]
    return _start_containers(ids, operation="restart") if ids else 0


def cmd_rm(
    project_name: str,
    *,
    definition: Project | None,
    only: list[str],
    stop: bool,
    force: bool = False,
) -> int:
    rows = _ordered_project_containers(
        project_name,
        definition=definition,
        only=only,
        reverse=True,
    )
    running = [row for row in rows if row.get("state") == "running"]
    if running and stop:
        rc = _stop_containers([_container_ident(row) for row in running])
        if rc != 0:
            return rc
    elif running:
        names = ", ".join(
            str(row.get("labels", {}).get(LABEL_SERVICE) or _container_ident(row))
            for row in running
        )
        _warn(f"running service container(s) not removed: {names}; use --stop")
    removable = (
        rows if stop else [row for row in rows if row.get("state") != "running"]
    )
    ids = [_container_ident(row) for row in removable]
    return _rm_containers_by_id(ids, force=force) if ids else 0


def cmd_exec(
    project_name: str,
    *,
    argv: list[str],
) -> int:
    detach = False
    no_tty = False
    interactive = True
    forwarded: list[str] = []
    service: str | None = None
    command: list[str] = []

    i = 0
    while i < len(argv):
        raw = argv[i]
        if raw == "--":
            i += 1
            if i < len(argv):
                service = argv[i]
                command = argv[i + 1 :]
            break
        if not raw.startswith("-"):
            service = raw
            command = argv[i + 1 :]
            break
        arg, inline = _split_long(raw)
        if arg in ("-d", "--detach"):
            detach = _parse_bool_flag(arg, inline)
            i += 1
            continue
        if arg in ("-T", "--no-TTY"):
            no_tty = _parse_bool_flag(arg, inline)
            i += 1
            continue
        if arg in ("-i", "--interactive"):
            interactive = _parse_bool_flag(arg, inline)
            i += 1
            continue

        key, val_inline, canonical = _compose_exec_value_option(raw)
        if key is not None:
            if val_inline is None:
                if i + 1 >= len(argv):
                    raise ShimError(f"compose: {raw} requires a value", 64)
                val_inline = argv[i + 1]
                i += 2
            else:
                i += 1
            forwarded.extend([canonical, val_inline])
            continue
        raise ShimError(f"compose: unsupported exec option: {raw}", 64)

    if service is None:
        raise ShimError("compose: exec requires a service", 64)
    if not command:
        raise ShimError("compose: exec requires a command", 64)
    [row] = _ordered_project_containers(
        project_name,
        definition=None,
        only=[service],
    )

    use_tty = (not no_tty) and sys.stdin.isatty() and sys.stdout.isatty()
    exec_opts: list[str] = []
    if detach:
        exec_opts.append("--detach")
    else:
        if interactive:
            exec_opts.append("-i")
        if use_tty:
            exec_opts.append("-t")
    exec_opts.extend(forwarded)
    return _run_container_passthrough(
        ["exec", *exec_opts, _container_ident(row), *command],
        stdin=sys.stdin if (interactive and not detach) else subprocess.DEVNULL,
    )


def _compose_exec_value_option(
    raw: str,
) -> tuple[str | None, str | None, str]:
    long_names = {
        "--env": "-e",
        "--env-file": "--env-file",
        "--user": "--user",
        "--workdir": "-w",
    }
    short_names = {"-e": "-e", "-u": "--user", "-w": "-w"}
    if raw.startswith("--"):
        key, sep, value = raw.partition("=")
        canonical = long_names.get(key)
        if canonical is not None:
            return key, value if sep else None, canonical
        return None, None, ""
    key = raw[:2]
    canonical = short_names.get(key)
    if canonical is None:
        return None, None, ""
    return key, raw[2:] or None, canonical


# ========================================================================== #
# Image resolution & build
# ========================================================================== #


def _resolve_image(
    service: Service,
    project: Project,
    *,
    build: bool,
    no_build: bool,
    warned: set[str] | None = None,
) -> str:
    spec = service.spec
    if "build" in spec and not no_build:
        tag = _as_str(spec.get("image")) or f"{project.name}-{service.name}"
        if build or not _image_exists(tag):
            _run_build(service, project, tag, warned=warned)
        return tag
    image = _as_str(spec.get("image"))
    if not image:
        raise ShimError(
            f"compose: service {service.name!r} has neither 'image' nor 'build'",
            64,
        )
    return image


def _image_exists(tag: str) -> bool:
    result = _run_container_capture(["image", "inspect", tag])
    return result.returncode == 0


def _build_args_for_service(
    service: Service,
    project: Project,
    tag: str,
    *,
    warned: set[str] | None = None,
) -> list[str]:
    warned_set = warned if warned is not None else set()
    build = service.spec["build"]
    build_args: list[str] = []
    target: str | None = None
    platforms: list[str] = []
    labels: list[str] = []
    if isinstance(build, str):
        context = build
        dockerfile = None
    elif isinstance(build, dict):
        for raw_key in build:
            key = str(raw_key)
            if key in SUPPORTED_BUILD_KEYS or key.startswith("x-"):
                continue
            if key in UNSUPPORTED_BUILD_KEYS:
                marker = f"{service.name}:build.{key}"
                if marker not in warned_set:
                    _warn(
                        f"service {service.name!r}: 'build.{key}' ignored — "
                        f"{UNSUPPORTED_BUILD_KEYS[key]}"
                    )
                    warned_set.add(marker)
                continue
            raise ShimError(
                f"compose: service {service.name!r} has unsupported build option: {key!r}",
                64,
            )
        context = _as_str(build.get("context") or ".")
        dockerfile = build.get("dockerfile")
        raw_args = build.get("args")
        if raw_args is not None:
            if isinstance(raw_args, dict):
                for key, value in raw_args.items():
                    if value is None:
                        build_args.append(str(key))
                    else:
                        build_args.append(f"{key}={_as_str(value)}")
            elif isinstance(raw_args, list):
                for entry in raw_args:
                    build_args.append(_as_str(entry))
            else:
                raise ShimError(
                    f"compose: service {service.name!r} 'build.args' must be a mapping or list",
                    64,
                )
        if build.get("target") is not None:
            target = _as_str(build["target"]).strip() or None
        raw_platforms = build.get("platforms")
        if raw_platforms is not None:
            if not isinstance(raw_platforms, list):
                raise ShimError(
                    f"compose: service {service.name!r} 'build.platforms' must be a list",
                    64,
                )
            platforms = [_as_str(item) for item in raw_platforms]
        raw_labels = build.get("labels")
        if raw_labels is not None:
            if isinstance(raw_labels, dict):
                labels = [f"{k}={_as_str(v)}" for k, v in raw_labels.items()]
            elif isinstance(raw_labels, list):
                labels = [_as_str(item) for item in raw_labels]
            else:
                raise ShimError(
                    f"compose: service {service.name!r} 'build.labels' must be a mapping or list",
                    64,
                )
    else:
        raise ShimError(
            f"compose: service {service.name!r} has an invalid 'build'",
            64,
        )

    context_path = (
        context if os.path.isabs(context) else os.path.join(project.directory, context)
    )
    args = ["build", "--tag", tag]
    if dockerfile:
        df = _as_str(dockerfile)
        df_path = df if os.path.isabs(df) else os.path.join(context_path, df)
        args.extend(["--file", df_path])
    if target:
        args.extend(["--target", target])
    for plat in platforms:
        args.extend(["--platform", plat])
    for label in labels:
        args.extend(["--label", label])
    for arg_item in build_args:
        args.extend(["--build-arg", arg_item])
    args.append(context_path)
    return args


def _run_build(
    service: Service,
    project: Project,
    tag: str,
    *,
    warned: set[str] | None = None,
) -> None:
    args = _build_args_for_service(service, project, tag, warned=warned)
    print(f"Building {tag} for service {service.name} ...")
    result = _run_container_passthrough(args)
    if result != 0:
        raise ShimError(f"compose: build failed for service {service.name!r}", result)


# ========================================================================== #
# Log streaming
# ========================================================================== #


class _Stub:
    """Minimal service-like object for log streaming of existing containers."""

    def __init__(self, name: str, container_name: str):
        self.name = name
        self._container_name = container_name

    @property
    def container_name(self) -> str:
        return self._container_name


def _stream_logs(project: Project | None, services: list[Any], *, follow: bool) -> int:
    targets: list[tuple[str, str]] = []
    for service in services:
        if isinstance(service, _Stub):
            name = service.container_name
        else:
            name = service.container_name or f"{project.name}-{service.name}-1"  # type: ignore[union-attr]
        targets.append((service.name, name))

    if not targets:
        return 0
    if len(targets) == 1 or not follow:
        rc = 0
        for _label, name in targets:
            args = ["logs"]
            if follow:
                args.append("--follow")
            args.append(name)
            result = _run_container_passthrough(args)
            rc = rc or result
        return rc

    # Multiple services + follow: one thread per container, prefixed output.
    proc_lock = threading.Lock()
    output_lock = threading.Lock()
    stop_event = threading.Event()
    children: list[subprocess.Popen[str]] = []
    threads: list[threading.Thread] = []
    first_error: int | None = None
    broken_pipe = False
    sigterm_received = False

    def _reap_proc(proc: subprocess.Popen[str]) -> None:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError):
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError):
                pass

    def _follow_prefixed(label: str, name: str) -> None:
        nonlocal first_error, broken_pipe
        if stop_event.is_set():
            return
        try:
            proc = subprocess.Popen(
                [_container_bin(), "logs", "--follow", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
        except OSError as exc:
            with proc_lock:
                if first_error is None:
                    first_error = 1
            _warn(f"failed to stream logs for {name}: {exc}")
            return
        with proc_lock:
            if stop_event.is_set():
                early_stop = True
            else:
                early_stop = False
                children.append(proc)
        if early_stop:
            _reap_proc(proc)
            return
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if stop_event.is_set():
                    break
                if not line.endswith("\n"):
                    line += "\n"
                try:
                    with output_lock:
                        sys.stdout.write(f"{label}  | {line}")
                        sys.stdout.flush()
                except BrokenPipeError:
                    with proc_lock:
                        broken_pipe = True
                    stop_event.set()
                    break
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                rc = None
            if not stop_event.is_set() and rc not in (None, 0):
                norm_rc = 128 + (-rc) if rc < 0 else rc
                with proc_lock:
                    if first_error is None:
                        first_error = norm_rc

    def _terminate_children() -> None:
        stop_event.set()
        with proc_lock:
            procs = list(children)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + 1.0
        for proc in procs:
            if proc.poll() is None:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError):
                    pass

    previous_sigterm: Any = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread():
        prev = signal.getsignal(signal.SIGTERM)
        if prev != signal.SIG_IGN:
            previous_sigterm = prev

            def _on_sigterm(_signum: int, _frame: Any) -> None:
                nonlocal sigterm_received
                sigterm_received = True
                stop_event.set()

            signal.signal(signal.SIGTERM, _on_sigterm)
            installed_sigterm = True

    for label, name in targets:
        thread = threading.Thread(
            target=_follow_prefixed, args=(label, name), daemon=True
        )
        thread.start()
        threads.append(thread)
    try:
        while not stop_event.is_set() and any(thread.is_alive() for thread in threads):
            for thread in threads:
                if stop_event.is_set():
                    break
                thread.join(timeout=0.05)
    except KeyboardInterrupt:
        _terminate_children()
        for thread in threads:
            thread.join(timeout=1.0)
        return 130
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        _terminate_children()
        for thread in threads:
            thread.join(timeout=1.0)
    if sigterm_received:
        return 143
    if broken_pipe:
        return 141
    if first_error is not None:
        return first_error
    return 0


# ========================================================================== #
# Entry point
# ========================================================================== #


def _warn(message: str) -> None:
    print(f"docker-for-apple-container: compose: {message}", file=sys.stderr)


_USAGE = (
    "docker compose [-f FILE] [-p NAME] "
    "<up|down|ps|logs|build|pull|exec|start|stop|restart|rm|config|ls> [options]"
)


def main(argv: list[str]) -> int:
    """Parse `docker compose` global flags, then dispatch the subcommand."""
    file: str | None = None
    project_name: str | None = None
    project_dir: str | None = None
    env_file: str | None = None

    try:
        i = 0
        while i < len(argv):
            raw = argv[i]
            if raw in ("-h", "--help"):
                print(_USAGE)
                return 0
            if (
                raw.startswith("-f")
                and not raw.startswith("--")
                and len(raw) > 2
            ):
                if file is not None:
                    raise ShimError(
                        "compose: multiple -f/--file options are not supported",
                        64,
                    )
                file = raw[2:]
                i += 1
                continue
            if (
                raw.startswith("-p")
                and not raw.startswith("--")
                and len(raw) > 2
            ):
                project_name = raw[2:]
                i += 1
                continue
            arg, inline = _split_long(raw)
            if arg in ("-f", "--file"):
                if file is not None:
                    raise ShimError(
                        "compose: multiple -f/--file options are not supported",
                        64,
                    )
                file, i = _consume_value(argv, i, arg, inline)
                continue
            if arg in ("-p", "--project-name"):
                project_name, i = _consume_value(argv, i, arg, inline)
                continue
            if arg == "--project-directory":
                project_dir, i = _consume_value(argv, i, arg, inline)
                continue
            if arg == "--env-file":
                env_file, i = _consume_value(argv, i, arg, inline)
                continue
            break

        rest = argv[i:]
        if not rest:
            print(_USAGE)
            return 0
        sub, sub_args = rest[0], rest[1:]

        return _dispatch(
            sub,
            sub_args,
            file=file,
            project_name=project_name,
            project_dir=project_dir,
            env_file=env_file,
        )
    except ShimError as exc:
        return _die(str(exc), exc.code)


def _dispatch(
    sub: str,
    sub_args: list[str],
    *,
    file: str | None,
    project_name: str | None,
    project_dir: str | None,
    env_file: str | None,
) -> int:
    def project() -> Project:
        return _load_project(
            file=file,
            project_name=project_name,
            project_dir=project_dir,
            env_file=env_file,
        )

    def optional_project() -> Project | None:
        directory = os.path.abspath(project_dir or os.getcwd())
        try:
            _find_compose_file(file, directory)
        except ShimError:
            if file is not None:
                raise
            return None
        return project()

    def resolved_name() -> str:
        # Label-only verbs need only the project name; avoid requiring a file,
        # but do not swallow syntax errors or missing explicit files.
        if project_name:
            return _sanitize_project_name(project_name)
        env_name = os.environ.get("COMPOSE_PROJECT_NAME")
        if env_name:
            return _sanitize_project_name(env_name)
        definition = optional_project()
        if definition is not None:
            return definition.name
        directory = os.path.abspath(project_dir or os.getcwd())
        return _sanitize_project_name(
            os.path.basename(directory.rstrip("/")) or "default"
        )

    if sub == "up":
        opts = _parse_flags(
            sub_args, bools={"-d", "--detach", "--build", "--no-build"}
        )
        build_flag = opts.flag("--build")
        no_build_flag = opts.flag("--no-build")
        if build_flag and no_build_flag:
            raise ShimError(
                "compose: --build and --no-build cannot be used together",
                64,
            )
        return cmd_up(
            project(),
            detach=opts.flag("-d") or opts.flag("--detach"),
            build=build_flag,
            no_build=no_build_flag,
            only=opts.positionals,
        )
    if sub == "down":
        opts = _parse_flags(sub_args, bools={"-v", "--volumes"})
        definition = optional_project()
        name = definition.name if definition is not None else resolved_name()
        return cmd_down(
            name,
            definition=definition,
            remove_volumes=opts.flag("-v") or opts.flag("--volumes"),
            only=opts.positionals,
        )
    if sub == "ps":
        opts = _parse_flags(sub_args, bools={"-q", "--quiet", "-a", "--all"})
        return cmd_ps(
            resolved_name(),
            quiet=opts.flag("-q") or opts.flag("--quiet"),
            show_all=opts.flag("-a") or opts.flag("--all"),
        )
    if sub == "logs":
        opts = _parse_flags(sub_args, bools={"-f", "--follow"})
        return cmd_logs(
            resolved_name(),
            follow=opts.flag("-f") or opts.flag("--follow"),
            only=opts.positionals,
        )
    if sub == "build":
        opts = _parse_flags(sub_args, bools=set())
        return cmd_build(project(), only=opts.positionals)
    if sub == "pull":
        opts = _parse_flags(sub_args, bools=set())
        return cmd_pull(project(), only=opts.positionals)
    if sub == "exec":
        return cmd_exec(resolved_name(), argv=sub_args)
    if sub in {"start", "stop", "restart", "rm"}:
        definition = optional_project()
        name = definition.name if definition is not None else resolved_name()
        if sub == "start":
            opts = _parse_flags(sub_args, bools=set())
            return cmd_start(
                name,
                definition=definition,
                only=opts.positionals,
            )
        if sub == "stop":
            timeout, services = _parse_timeout_services(sub_args)
            return cmd_stop(
                name,
                definition=definition,
                only=services,
                timeout=timeout,
            )
        if sub == "restart":
            timeout, services = _parse_timeout_services(sub_args)
            return cmd_restart(
                name,
                definition=definition,
                only=services,
                timeout=timeout,
            )
        opts = _parse_flags(
            sub_args,
            bools={"-f", "--force", "-s", "--stop", "-fs", "-sf"},
        )
        return cmd_rm(
            name,
            definition=definition,
            only=opts.positionals,
            stop=(
                opts.flag("-s")
                or opts.flag("--stop")
                or opts.flag("-fs")
                or opts.flag("-sf")
            ),
            force=(
                opts.flag("-f")
                or opts.flag("--force")
                or opts.flag("-fs")
                or opts.flag("-sf")
            ),
        )
    if sub == "config":
        opts = _parse_flags(sub_args, bools=set())
        if opts.positionals:
            raise ShimError(
                f"compose: config does not accept positional arguments: "
                f"{' '.join(opts.positionals)}",
                64,
            )
        return cmd_config(project())
    if sub == "ls":
        opts = _parse_flags(sub_args, bools=set())
        if opts.positionals:
            raise ShimError(
                f"compose: ls does not accept positional arguments: "
                f"{' '.join(opts.positionals)}",
                64,
            )
        return cmd_ls()
    return _die(f"compose: unsupported subcommand: {sub}", 64)


# --------------------------------------------------------------------------- #
# Tiny flag parser for subcommands (boolean flags + positional service names).
# --------------------------------------------------------------------------- #


class _Flags:
    def __init__(self, present: set[str], positionals: list[str]):
        self._present = present
        self.positionals = positionals

    def flag(self, name: str) -> bool:
        return name in self._present


def _parse_flags(argv: list[str], *, bools: set[str]) -> _Flags:
    present: set[str] = set()
    positionals: list[str] = []
    i = 0
    while i < len(argv):
        raw = argv[i]
        if raw == "--":
            positionals.extend(argv[i + 1 :])
            break
        arg, inline = _split_long(raw)
        if arg in bools:
            if _parse_bool_flag(arg, inline):
                present.add(arg)
            else:
                present.discard(arg)
        elif raw.startswith("-"):
            raise ShimError(f"compose: unsupported option: {raw}", 64)
        else:
            positionals.append(raw)
        i += 1
    return _Flags(present, positionals)


def _parse_timeout_services(argv: list[str]) -> tuple[str | None, list[str]]:
    timeout: str | None = None
    services: list[str] = []
    i = 0
    while i < len(argv):
        raw = argv[i]
        if raw == "--":
            services.extend(argv[i + 1 :])
            break
        arg, inline = _split_long(raw)
        if arg in ("-t", "--timeout"):
            timeout, i = _consume_value(argv, i, arg, inline)
            continue
        if raw.startswith("-t") and raw != "-t" and not raw.startswith("--"):
            timeout = raw[2:]
            i += 1
            continue
        if raw.startswith("-"):
            raise ShimError(f"compose: unsupported option: {raw}", 64)
        services.append(raw)
        i += 1
    return timeout, services
