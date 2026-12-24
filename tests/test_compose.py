"""Tests for the `docker compose` subset.

Two layers:

* Pure-unit tests for the YAML parser, interpolation, and translation
  helpers — no subprocess, no fake binary.
* End-to-end tests that drive `bin/docker compose ...` against a fake
  `container` binary which records state in a JSON file, so we can assert the
  stateless label-based orchestration without starting real VMs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCKER = ROOT / "bin" / "docker"

sys.path.insert(0, str(ROOT / "src"))

from container_docker_shim import compose  # noqa: E402


# A fake `container` that models just enough of Apple's CLI for compose:
# run (records labels, entrypoint/cmd + a synthetic IP), list --format json,
# inspect (with a status.networks IPv4), image inspect (a fixed
# ENTRYPOINT/CMD), stop/rm, network/volume create/inspect/list/rm, exec.
FAKE_CONTAINER = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

STATE = Path(os.environ["FAKE_CONTAINER_STATE"])


def load():
    try:
        d = json.loads(STATE.read_text())
    except FileNotFoundError:
        d = {"containers": {}, "networks": {}, "volumes": {}, "ip": 1, "exec_log": []}
    d.setdefault("net_index", {})
    d.setdefault("action_log", [])
    return d


def save(d):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(d))


def take(a, i):
    if a[i].startswith("--") and "=" in a[i]:
        return a[i].split("=", 1)[1], i + 1
    return a[i + 1], i + 2


a = sys.argv[1:]

if a[:1] == ["--version"]:
    print("container CLI version 1.8.0 (fake)"); raise SystemExit(0)
if a[:2] == ["system", "status"]:
    print("apiserver is running"); raise SystemExit(0)

if a[:1] == ["run"]:
    d = load()
    name = None
    labels = {}
    networks = []
    dns = []
    dns_search = []
    dns_opt = []
    env_vars = []
    mounts = []
    ulimits = []
    shm_size = None
    tmpfs = []
    ports = []
    flags = []
    image = None
    cmd = []
    entry = None
    value = {"--name","--label","--network","-e","--env","-p","--publish","-v",
             "--mount","--tmpfs","--cpus","--memory","--user","-w","--workdir",
             "--cwd","--entrypoint","--platform","--cap-add","--cap-drop",
             "--ulimit","--shm-size","--dns","--dns-search","--dns-option"}
    boolean = {"-d","-i","-t","--init","--read-only","--rm","--no-dns"}
    i = 1
    while i < len(a):
        arg = a[i]
        key = arg.split("=",1)[0] if arg.startswith("--") else arg
        if key in boolean:
            flags.append(key)
            i += 1; continue
        if key in value:
            v, i = take(a, i)
            if key == "--name": name = v
            elif key == "--label":
                k, _, val = v.partition("="); labels[k] = val
            elif key == "--network": networks.append(v)
            elif key == "--dns": dns.append(v)
            elif key == "--dns-search": dns_search.append(v)
            elif key == "--dns-option": dns_opt.append(v)
            elif key in ("-e", "--env"): env_vars.append(v)
            elif key in ("--mount", "-v"): mounts.append((key, v))
            elif key == "--ulimit": ulimits.append(v)
            elif key == "--shm-size": shm_size = v
            elif key == "--tmpfs": tmpfs.append(v)
            elif key in ("-p", "--publish"): ports.append(v)
            elif key == "--entrypoint": entry = v
            continue
        image = arg; cmd = a[i+1:]; break
    if not name:
        name = "fake-%d" % len(d["containers"])
    if not networks:
        networks = ["default"]
    status_networks = []
    for net in networks:
        if net not in d["net_index"]:
            d["net_index"][net] = 65 + len(d["net_index"])
        octet = d["net_index"][net]
        ip = "192.168.%d.%d" % (octet, d["ip"]); d["ip"] += 1
        status_networks.append({"network": net,
                                "ipv4Address": ip + "/24",
                                "ipv4Gateway": "192.168.%d.1" % octet})
    d["containers"][name] = {
        "id": name, "name": name, "image": image or "",
        "labels": labels, "networks": networks, "dns": dns,
        "dns_search": dns_search, "dns_opt": dns_opt,
        "env": env_vars, "mounts": mounts, "ulimits": ulimits,
        "shm_size": shm_size, "tmpfs": tmpfs, "ports": ports,
        "flags": flags,
        "entrypoint": entry, "cmd": cmd,
        "configuration": {"id": name, "labels": labels,
                          "image": {"reference": image or ""}},
        "status": {"state": "running", "networks": status_networks},
    }
    save(d); print(name); raise SystemExit(0)

if a[:1] == ["build"]:
    d = load()
    d.setdefault("build_log", []).append(a[1:])
    d["action_log"].append(["build", *a[1:]])
    save(d)
    if os.environ.get("FAKE_BUILD_FAIL") == "1":
        print("fake build failed", file=sys.stderr); raise SystemExit(1)
    print("BUILT"); raise SystemExit(0)

if a[:2] == ["image", "inspect"]:
    missing = [x for x in os.environ.get("FAKE_MISSING_IMAGES", "").split(",") if x]
    if a[-1] in missing:
        print("no such image", file=sys.stderr); raise SystemExit(1)
    print(json.dumps([{"configuration": {"name": a[-1]}, "variants": [
        {"platform": {"os": "linux", "architecture": "arm64"},
         "config": {"config": {"Entrypoint": ["/entry"], "Cmd": ["serve"]}}}]}]))
    raise SystemExit(0)

if a[:2] == ["image", "pull"]:
    d = load(); d["action_log"].append(["pull", a[-1]])
    save(d); print("PULLED " + a[-1]); raise SystemExit(0)

if a[:1] == ["list"]:
    d = load(); allc = "--all" in a
    rows = [c for c in d["containers"].values()
            if allc or c["status"]["state"] == "running"]
    print(json.dumps([{k: c[k] for k in ("id", "configuration", "status")} for c in rows])); raise SystemExit(0)

if a[:1] == ["inspect"]:
    d = load(); ident = a[-1]; c = d["containers"].get(ident)
    if not c:
        print("No such container", file=sys.stderr); raise SystemExit(1)
    print(json.dumps([{k: c[k] for k in ("id", "configuration", "status")}])); raise SystemExit(0)

if a[:1] == ["stop"]:
    d = load(); ident = a[-1]
    if ident in d["containers"]:
        d["containers"][ident]["status"]["state"] = "stopped"
    d["action_log"].append(["stop", ident])
    save(d); print(ident); raise SystemExit(0)

if a[:1] == ["start"]:
    d = load(); ident = a[-1]
    if ident in d["containers"]:
        d["containers"][ident]["status"]["state"] = "running"
    d["action_log"].append(["start", ident])
    save(d); print(ident); raise SystemExit(0)

if a[:1] == ["rm"]:
    d = load(); ident = a[-1]
    if os.environ.get("FAKE_RM_FAIL") == ident:
        print("fake rm failed", file=sys.stderr); raise SystemExit(1)
    d["containers"].pop(ident, None)
    d["action_log"].append(["rm", ident])
    save(d); print(ident); raise SystemExit(0)

if a[:1] == ["exec"]:
    d = load()
    # skip exec opts, find container id then command
    i = 1
    exec_user = None
    exec_flags = []
    while i < len(a) and a[i].startswith("-"):
        if a[i] in ("--user", "-u") and i + 1 < len(a):
            exec_user = a[i + 1]
            i += 2
        elif a[i] in ("-e", "-w", "--env-file"):
            i += 2
        else:
            exec_flags.append(a[i])
            i += 1
    ident = a[i]; cmd = a[i+1:]
    if ident in os.environ.get("FAKE_NO_SHELL", "").split(","):
        print("no such executable: sh", file=sys.stderr); raise SystemExit(1)
    d["exec_log"].append({"container": ident, "user": exec_user, "flags": exec_flags, "cmd": cmd})
    d["action_log"].append(["exec", ident, *cmd])
    save(d); raise SystemExit(0)

if a[:1] in (["cp"], ["copy"]):
    d = load(); src, dst = a[1], a[2]
    if ":" in src:  # container -> local
        ident, _, path = src.partition(":")
        files = d["containers"].get(ident, {}).get("files", {})
        Path(dst).write_text(files.get(path, "127.0.0.1 localhost\n"))
    else:           # local -> container
        ident, _, path = dst.partition(":")
        d["containers"].setdefault(ident, {}).setdefault("files", {})[path] = Path(src).read_text()
        save(d)
    raise SystemExit(0)

if a[:1] == ["logs"]:
    if "--follow" in a and os.environ.get("FAKE_LOGS_STREAM") == "1":
        import time
        name = a[-1]
        print("line from " + name, flush=True)
        time.sleep(30)
        raise SystemExit(0)
    if "--follow" in a and os.environ.get("FAKE_LOGS_BINARY_FAIL") == "1":
        name = a[-1]
        sys.stdout.buffer.write(b"\xff\xfe" + name.encode("utf-8"))
        sys.stdout.buffer.flush()
        raise SystemExit(7 if name.endswith("-db-1") else 0)
    print("LOGS " + " ".join(x for x in a[1:] if not x.startswith("-")))
    raise SystemExit(0)

if a[:2] == ["network", "create"]:
    d = load(); labels = {}; internal = False; name = None; i = 2
    while i < len(a):
        if a[i] == "--label":
            v, i = take(a, i); k,_,val = v.partition("="); labels[k]=val; continue
        if a[i] == "--internal": internal = True; i += 1; continue
        name = a[i]; i += 1
    d["networks"][name] = {"configuration": {"name": name, "labels": labels, "internal": internal}, "id": name}
    save(d); print(name); raise SystemExit(0)

if a[:2] == ["network", "inspect"]:
    d = load(); name = a[-1]
    if name not in d["networks"]:
        print("no such network", file=sys.stderr); raise SystemExit(1)
    print(json.dumps([d["networks"][name]])); raise SystemExit(0)

if a[:2] == ["network", "list"]:
    d = load(); print(json.dumps(list(d["networks"].values()))); raise SystemExit(0)

if a[:2] == ["network", "rm"]:
    d = load(); name = a[-1]; d["networks"].pop(name, None)
    save(d); print(name); raise SystemExit(0)

if a[:2] == ["volume", "create"]:
    d = load(); labels = {}; name = None; i = 2
    while i < len(a):
        if a[i] == "--label":
            v, i = take(a, i); k,_,val = v.partition("="); labels[k]=val; continue
        name = a[i]; i += 1
    d["volumes"][name] = {"configuration": {"name": name, "labels": labels}, "id": name}
    save(d); print(name); raise SystemExit(0)

if a[:2] == ["volume", "inspect"]:
    d = load(); name = a[-1]
    if name not in d["volumes"]:
        print("no such volume", file=sys.stderr); raise SystemExit(1)
    print(json.dumps([d["volumes"][name]])); raise SystemExit(0)

if a[:2] == ["volume", "list"]:
    d = load(); print(json.dumps(list(d["volumes"].values()))); raise SystemExit(0)

if a[:2] == ["volume", "rm"]:
    d = load(); name = a[-1]; d["volumes"].pop(name, None)
    save(d); print(name); raise SystemExit(0)

print("unsupported fake container args: " + " ".join(a), file=sys.stderr)
raise SystemExit(2)
"""


# --------------------------------------------------------------------------- #
# Pure-unit tests (no subprocess)
# --------------------------------------------------------------------------- #


class ParserTests(unittest.TestCase):
    def test_nested_map_and_seq(self) -> None:
        doc = compose.parse_yaml(
            textwrap.dedent(
                """
                services:
                  web:
                    image: nginx:latest
                    ports:
                      - "8080:80"
                    environment:
                      FOO: bar
                """
            )
        )
        self.assertEqual(doc["services"]["web"]["image"], "nginx:latest")
        self.assertEqual(doc["services"]["web"]["ports"], ["8080:80"])
        self.assertEqual(doc["services"]["web"]["environment"], {"FOO": "bar"})

    def test_flow_collections(self) -> None:
        doc = compose.parse_yaml("services:\n  a:\n    depends_on: [x, y]\n    networks: {n: null}\n")
        self.assertEqual(doc["services"]["a"]["depends_on"], ["x", "y"])
        self.assertEqual(doc["services"]["a"]["networks"], {"n": None})

    def test_scalar_typing(self) -> None:
        doc = compose.parse_yaml("a: true\nb: 42\nc: 1.5\nd: ~\ne: 'quoted'\n")
        self.assertEqual(doc, {"a": True, "b": 42, "c": 1.5, "d": None, "e": "quoted"})

    def test_comments_and_blank_lines(self) -> None:
        doc = compose.parse_yaml("# top\nservices:\n  a:  # inline\n    image: x  # trailing\n")
        self.assertEqual(doc["services"]["a"]["image"], "x")

    def test_list_of_maps(self) -> None:
        doc = compose.parse_yaml(
            textwrap.dedent(
                """
                services:
                  a:
                    image: x
                    ulimits:
                      - nofile=1024
                """
            )
        )
        self.assertEqual(doc["services"]["a"]["ulimits"], ["nofile=1024"])

    def test_quotes_escapes_and_comments(self) -> None:
        doc = compose.parse_yaml(
            'a: "a \\"b\\" # keep"\n'
            "b: 'it''s # keep'\n"
            "c: don't fail # trailing comment\n"
            'd: {"a":"b # keep","c":1,"url":"https://x:80"}\n'
            "e: {'a':1}\n"
            'f: "line1\\n\\t\\/\\\\\\a\\b\\v\\f\\r\\e\\ \\0\\x41\\u0042\\U0001F600"\n'
            'g: "literal\\\ttab"\n'
        )
        self.assertEqual(doc["a"], 'a "b" # keep')
        self.assertEqual(doc["b"], "it's # keep")
        self.assertEqual(doc["c"], "don't fail")
        self.assertEqual(doc["d"], {"a": "b # keep", "c": 1, "url": "https://x:80"})
        self.assertEqual(doc["e"], {"a": 1})
        self.assertEqual(doc["f"], "line1\n\t/\\\a\b\v\f\r\x1b \0AB\U0001F600")
        self.assertEqual(doc["g"], "literal\ttab")

    def test_literal_tab_in_value_preserved_and_tab_indent_rejected(self) -> None:
        doc = compose.parse_yaml('a: "x\ty"\nb: p\tq\n')
        self.assertEqual(doc["a"], "x\ty")
        self.assertEqual(doc["b"], "p\tq")
        with self.assertRaises(compose.ShimError) as ctx:
            compose.parse_yaml("services:\n\tweb:\n\t\timage: nginx\n")
        self.assertEqual(ctx.exception.code, 64)

    def test_yaml12_strict_booleans_nulls_and_numbers(self) -> None:
        doc = compose.parse_yaml(
            textwrap.dedent(
                """
                b1: true
                b2: True
                b3: TRUE
                b4: false
                b5: False
                b6: FALSE
                s1: yes
                s2: no
                s3: on
                s4: off
                n1: null
                n2: Null
                n3: NULL
                n4: ~
                i1: 0
                i2: -42
                i3: +7
                f1: 1.5
                f2: 1e5
                str_u: 1_000
                str_z1: 0123
                str_z2: 0755
                str_z3: 00
                str_inf: inf
                str_nan: nan
                """
            )
        )
        self.assertIs(doc["b1"], True)
        self.assertIs(doc["b2"], True)
        self.assertIs(doc["b3"], True)
        self.assertIs(doc["b4"], False)
        self.assertIs(doc["b5"], False)
        self.assertIs(doc["b6"], False)
        self.assertEqual((doc["s1"], doc["s2"], doc["s3"], doc["s4"]), ("yes", "no", "on", "off"))
        self.assertEqual((doc["n1"], doc["n2"], doc["n3"], doc["n4"]), (None, None, None, None))
        self.assertEqual((doc["i1"], doc["i2"], doc["i3"]), (0, -42, 7))
        self.assertEqual((doc["f1"], doc["f2"]), (1.5, 1e5))
        self.assertEqual(doc["str_u"], "1_000")
        self.assertEqual(doc["str_z1"], "0123")
        self.assertEqual(doc["str_z2"], "0755")
        self.assertEqual(doc["str_z3"], "00")
        self.assertEqual(doc["str_inf"], "inf")
        self.assertEqual(doc["str_nan"], "nan")

    def test_flow_validation_and_trailing_comma(self) -> None:
        doc = compose.parse_yaml("a: [1, 2,]\nb: {x: 1, y: [2, 3],}\n")
        self.assertEqual(doc, {"a": [1, 2], "b": {"x": 1, "y": [2, 3]}})

        bad_inputs = [
            "a: [1, , 2]\n",
            "a: [, 1]\n",
            "a: [1, 2}\n",
            "a: [1, 2\n",
            "a: [1, 2] trailing\n",
            "a: {missing_colon}\n",
            'a: "unclosed\n',
            "a: 'unclosed\n",
            'a: "ok" trailing\n',
            'a: "\\z"\n',
            'a: "\\u12"\n',
            'a: "\\"\n',
        ]
        for snippet in bad_inputs:
            with self.subTest(snippet=snippet):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose.parse_yaml(snippet)
                self.assertEqual(ctx.exception.code, 64)

    def test_unsupported_yaml_constructs_rejected(self) -> None:
        self.assertEqual(compose.parse_yaml("---\na: 1\n"), {"a": 1})
        unsupported = [
            "---\na: 1\n---\nb: 2\n",
            "a: 1\n...\n",
            "a: |\n  hello\n",
            "a: >-\n  hello\n",
            "a: |2-\n  hello\n",
            "a: &anchor\n  k: v\n",
            "a: *alias\n",
            "a:\n  <<: *base\n",
            "&k: v\n",
        ]
        for snippet in unsupported:
            with self.subTest(snippet=snippet):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose.parse_yaml(snippet)
                self.assertEqual(ctx.exception.code, 64)

    def test_seq_of_maps_indent_and_misaligned_continuation(self) -> None:
        doc = compose.parse_yaml(
            "items:\n"
            "  -   type: bind\n"
            "      source: ./a\n"
            "      target: /a\n"
        )
        self.assertEqual(
            doc["items"],
            [{"type": "bind", "source": "./a", "target": "/a"}],
        )
        # Misaligned continuation line must fail with exit 64, not drop silently.
        with self.assertRaises(compose.ShimError) as ctx:
            compose.parse_yaml("items:\n  - type: bind\n   source: ./a\n")
        self.assertEqual(ctx.exception.code, 64)
        # Tab after dash with continuation lines must fail with exit 64.
        with self.assertRaises(compose.ShimError) as ctx:
            compose.parse_yaml("items:\n  -\ttype: bind\n    source: ./a\n")
        self.assertEqual(ctx.exception.code, 64)

    def test_plain_scalars_with_embedded_quotes_and_block_scalar_diagnostic(self) -> None:
        doc = compose.parse_yaml(
            "note: a '90s classic # comment\n"
            'regex: foo["bar]\n'
            'url: http://x:"y\n'
            "items:\n"
            "  - a '90s classic\n"
            'flow_list: [a \'90s classic, "b, c"]\n'
            'flow_map: {"a":"b # keep", d: e \'90s}\n'
            "true: yes_key\n"
            "false: no_key\n"
            "null: empty_key\n"
            "fmap: {true: 1, null: 2}\n"
        )
        self.assertEqual(doc["note"], "a '90s classic")
        self.assertEqual(doc["regex"], 'foo["bar]')
        self.assertEqual(doc["url"], 'http://x:"y')
        self.assertEqual(doc["items"], ["a '90s classic"])
        self.assertEqual(doc["flow_list"], ["a '90s classic", "b, c"])
        self.assertEqual(doc["flow_map"], {"a": "b # keep", "d": "e '90s"})
        self.assertEqual(doc["true"], "yes_key")
        self.assertEqual(doc["false"], "no_key")
        self.assertEqual(doc[""], "empty_key")
        self.assertEqual(doc["fmap"], {"true": 1, "": 2})

        # Multiline block scalar containing unmatched quotes must report block
        # scalar error rather than a misleading unterminated quote error.
        with self.assertRaises(compose.ShimError) as ctx:
            compose.parse_yaml(
                'services:\n  app:\n    command: >\n      echo "unterminated\n      don\'t fail\n'
            )
        self.assertEqual(ctx.exception.code, 64)
        self.assertIn("block scalars", str(ctx.exception))

    def test_utf16_surrogate_escapes_rejected(self) -> None:
        for snippet in ('a: "\\uD800"\n', 'a: "\\uDFFF"\n', 'a: "\\U0000D83D"\n'):
            with self.subTest(snippet=snippet):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose.parse_yaml(snippet)
                self.assertEqual(ctx.exception.code, 64)

    def test_nested_inline_block_sequences(self) -> None:
        doc = compose.parse_yaml(
            "matrix:\n"
            "  - - a\n"
            "    - b\n"
            "  - - c\n"
            "deep:\n"
            "  - - - x\n"
        )
        self.assertEqual(doc["matrix"], [["a", "b"], ["c"]])
        self.assertEqual(doc["deep"], [[["x"]]])


class InterpolationTests(unittest.TestCase):
    def test_default_value(self) -> None:
        self.assertEqual(compose._interpolate_str("${X:-fallback}", {}), "fallback")
        self.assertEqual(compose._interpolate_str("${X:-fallback}", {"X": "set"}), "set")

    def test_required_missing_raises(self) -> None:
        with self.assertRaises(compose.ShimError):
            compose._interpolate_str("${X:?must set}", {})

    def test_literal_dollar(self) -> None:
        self.assertEqual(compose._interpolate_str("price is $$5", {}), "price is $5")

    def test_bare_var(self) -> None:
        self.assertEqual(compose._interpolate_str("$HOME/x", {"HOME": "/root"}), "/root/x")
        self.assertEqual(compose._interpolate_str("$100 $1FOO $_OK $FOO_1", {"_OK": "a", "FOO_1": "b"}), "$100 $1FOO a b")

    def test_nested_operators_empty_vs_unset_and_lazy(self) -> None:
        # Nested defaults and escaped $$ inside braces
        self.assertEqual(compose._interpolate_str("${A:-${B:-fallback}}", {}), "fallback")
        self.assertEqual(compose._interpolate_str("${A:-${B:-fallback}}", {"B": "bee"}), "bee")
        self.assertEqual(compose._interpolate_str("${A:-$$5}", {}), "$5")
        # Exact empty vs unset semantics for :-, -, :?, ?, :+, +
        self.assertEqual(compose._interpolate_str("${X:-d}", {"X": ""}), "d")
        self.assertEqual(compose._interpolate_str("${X-d}", {"X": ""}), "")
        self.assertEqual(compose._interpolate_str("${X-d}", {}), "d")
        with self.assertRaises(compose.ShimError) as ctx:
            compose._interpolate_str("${X:?err}", {"X": ""})
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(compose._interpolate_str("${X?err}", {"X": ""}), "")
        with self.assertRaises(compose.ShimError) as ctx:
            compose._interpolate_str("${X?err}", {})
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(compose._interpolate_str("${X:+alt}", {"X": ""}), "")
        self.assertEqual(compose._interpolate_str("${X:+alt}", {"X": "v"}), "alt")
        self.assertEqual(compose._interpolate_str("${X+alt}", {"X": ""}), "alt")
        self.assertEqual(compose._interpolate_str("${X+alt}", {}), "")
        # Lazy evaluation: unused branch must not fail
        self.assertEqual(compose._interpolate_str("${X:-${MISSING:?boom}}", {"X": "ok"}), "ok")
        self.assertEqual(compose._interpolate_str("${X:+${MISSING:?boom}}", {}), "")

    def test_invalid_interpolation_syntax_raises_64(self) -> None:
        for expr in ("${UNCLOSED", "${}", "${1BAD}", "${X!bad}", "${X:bad}"):
            with self.subTest(expr=expr):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose._interpolate_str(expr, {})
                self.assertEqual(ctx.exception.code, 64)

    def test_as_bool(self) -> None:
        for val, expected in (
            (True, True),
            (False, False),
            (None, False),
            ("true", True),
            ("True", True),
            ("TRUE", True),
            ("false", False),
            ("False", False),
            ("FALSE", False),
        ):
            self.assertIs(compose._as_bool(val, field="test"), expected)
        for bad in ("yes", "no", "1", 1, "maybe"):
            with self.assertRaises(compose.ShimError) as ctx:
                compose._as_bool(bad, field="test")
            self.assertEqual(ctx.exception.code, 64)


class TopoSortTests(unittest.TestCase):
    def test_dependency_order(self) -> None:
        doc = compose.parse_yaml(
            textwrap.dedent(
                """
                services:
                  web:
                    image: w
                    depends_on: [db, cache]
                  db:
                    image: d
                  cache:
                    image: c
                """
            )
        )
        proj = compose.Project("p", doc, "/tmp/p")
        order = [s.name for s in proj.topo_sorted()]
        self.assertLess(order.index("db"), order.index("web"))
        self.assertLess(order.index("cache"), order.index("web"))

    def test_cycle_detected(self) -> None:
        doc = compose.parse_yaml(
            textwrap.dedent(
                """
                services:
                  a:
                    image: a
                    depends_on: [b]
                  b:
                    image: b
                    depends_on: [a]
                """
            )
        )
        proj = compose.Project("p", doc, "/tmp/p")
        with self.assertRaises(compose.ShimError):
            proj.topo_sorted()


class TranslationTests(unittest.TestCase):
    def test_port_forms(self) -> None:
        self.assertEqual(compose._compose_port_to_publish("6379"), "0.0.0.0:6379:6379")
        self.assertEqual(compose._compose_port_to_publish("8080:80"), "0.0.0.0:8080:80")
        self.assertEqual(compose._compose_port_to_publish("443:443/tcp"), "0.0.0.0:443:443/tcp")
        self.assertEqual(
            compose._compose_port_to_publish("127.0.0.1:8080:80"), "127.0.0.1:8080:80"
        )

    def test_project_name_sanitize(self) -> None:
        self.assertEqual(compose._sanitize_project_name("My.App"), "my_app")
        self.assertEqual(compose._sanitize_project_name("---"), "default")

    def test_command_string_is_shell_split(self) -> None:
        # Compose splits string commands with shell lexical rules; it does NOT
        # wrap them in `sh -c` — that would smuggle `/bin/sh -c ...` into the
        # image ENTRYPOINT's argv (Dockerfile shell form is a different layer).
        self.assertEqual(
            compose._command_list("nginx -g 'daemon off;'"),
            ["nginx", "-g", "daemon off;"],
        )

    def test_command_list_passthrough(self) -> None:
        self.assertEqual(compose._command_list(["redis-server", "--port", "6379"]),
                         ["redis-server", "--port", "6379"])

    def test_compose_module_has_no_circular_import_on_cli(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, %r); "
                    "import container_docker_shim.compose; "
                    "assert 'container_docker_shim.cli' not in sys.modules"
                )
                % str(ROOT / "src"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_long_syntax_ports_and_rejections(self) -> None:
        self.assertEqual(
            compose._compose_port_to_publish(
                {
                    "target": 80,
                    "published": 8080,
                    "host_ip": "127.0.0.1",
                    "protocol": "udp",
                    "mode": "host",
                }
            ),
            "127.0.0.1:8080:80/udp",
        )
        self.assertEqual(compose._compose_port_to_publish({"target": 6379}), "0.0.0.0:6379:6379")
        self.assertEqual(
            compose._compose_port_to_publish({"target": 80, "published": 8080, "host_ip": "::1"}),
            "[::1]:8080:80",
        )
        self.assertEqual(
            compose._compose_port_to_publish({"target": 80, "published": 8080, "host_ip": "[::1]"}),
            "[::1]:8080:80",
        )
        for bad in (
            ":80",
            "127.0.0.1::80",
            "8000-8005:8000-8005",
            {"target": 80, "published": ""},
            {"target": 80, "mode": "ingress"},
            {"target": 80, "host_ip": "[::1"},
            {"target": 80, "host_ip": "::1]"},
            {"target": 80, "host_ip": "[]"},
            {"published": 80},
            {"target": 80, "unknown": 1},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose._compose_port_to_publish(bad)
                self.assertEqual(ctx.exception.code, 64)

    def test_command_list_invalid_shell_syntax_raises_64(self) -> None:
        with self.assertRaises(compose.ShimError) as ctx:
            compose._command_list('echo "unterminated')
        self.assertEqual(ctx.exception.code, 64)

    def test_bind_mount_with_colon_in_path_is_not_corrupted(self) -> None:
        proj = compose.Project("p", {"services": {}}, "/tmp/dir:with:colons")
        args_short, vol_key = compose._classify_and_translate_volume(
            "./cfg:/etc/cfg:ro", proj, set(), service_name="web", provision=False
        )
        self.assertIsNone(vol_key)
        self.assertEqual(
            args_short,
            ["--mount", "type=bind,source=/tmp/dir:with:colons/cfg,target=/etc/cfg,readonly"],
        )
        args_long, _ = compose._classify_and_translate_volume(
            {"type": "bind", "source": "./a:b", "target": "/etc/ab", "read_only": True},
            proj,
            set(),
            service_name="web",
            provision=False,
        )
        self.assertEqual(
            args_long,
            ["--mount", "type=bind,source=/tmp/dir:with:colons/a:b,target=/etc/ab,readonly"],
        )
        with self.assertRaises(compose.ShimError) as ctx:
            compose._classify_and_translate_volume(
                "./cfg:/etc/cfg:ro,rw", proj, set(), service_name="web", provision=False
            )
        self.assertEqual(ctx.exception.code, 64)
        with self.assertRaises(compose.ShimError) as ctx:
            compose._classify_and_translate_volume(
                {"type": "bind", "source": "./a,b", "target": "/etc/ab"},
                proj,
                set(),
                service_name="web",
                provision=False,
            )
        self.assertEqual(ctx.exception.code, 64)

    def test_ulimits_mapping_and_list(self) -> None:
        self.assertEqual(
            compose._translate_ulimits(
                {"nproc": 65535, "nofile": {"soft": 20000, "hard": 40000}},
                service_name="web",
            ),
            ["nproc=65535", "nofile=20000:40000"],
        )
        self.assertEqual(
            compose._translate_ulimits(["nofile=1024"], service_name="web"),
            ["nofile=1024"],
        )
        for bad in (
            {"nproc": True},
            {"nofile": {"hard": 40000}},
            {"nofile": {"soft": 100, "bogus": 1}},
            {"nofile": "not-an-int"},
            "nofile=1024",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(compose.ShimError) as ctx:
                    compose._translate_ulimits(bad, service_name="web")
                self.assertEqual(ctx.exception.code, 64)

    def test_resolve_service_env_precedence_and_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "a.env").write_text("A=from_a\nB=from_a\nC=from_a\n")
            (p / "b.env").write_text("B=from_b\nC=from_b\n")
            prev_host = os.environ.get("TEST_HOST_INHERIT")
            prev_missing = os.environ.pop("TEST_HOST_MISSING", None)
            os.environ["TEST_HOST_INHERIT"] = "hostval"
            try:
                args = compose._resolve_service_env(
                    {
                        "env_file": [
                            "a.env",
                            {"path": "b.env", "required": True},
                            {"path": "missing.env", "required": False},
                        ],
                        "environment": {
                            "C": "from_env",
                            "EMPTY": "",
                            "TEST_HOST_INHERIT": None,
                            "TEST_HOST_MISSING": None,
                        },
                    },
                    tmp,
                    service_name="web",
                )
            finally:
                if prev_host is None:
                    os.environ.pop("TEST_HOST_INHERIT", None)
                else:
                    os.environ["TEST_HOST_INHERIT"] = prev_host
                if prev_missing is not None:
                    os.environ["TEST_HOST_MISSING"] = prev_missing
            self.assertEqual(
                args,
                [
                    "-e", "A=from_a",
                    "-e", "B=from_b",
                    "-e", "C=from_env",
                    "-e", "EMPTY=",
                    "-e", "TEST_HOST_INHERIT",
                ],
            )
            with self.assertRaises(compose.ShimError) as ctx:
                compose._resolve_service_env(
                    {"env_file": ["does_not_exist.env"]}, tmp, service_name="web"
                )
            self.assertEqual(ctx.exception.code, 1)

    def test_resolve_resource_name(self) -> None:
        self.assertEqual(
            compose._resolve_resource_name("proj", "net", None, kind="network"),
            ("proj_net", False),
        )
        self.assertEqual(
            compose._resolve_resource_name("proj", "net", {"name": "custom"}, kind="network"),
            ("custom", False),
        )
        self.assertEqual(
            compose._resolve_resource_name("proj", "net", {"external": True}, kind="network"),
            ("net", True),
        )
        self.assertEqual(
            compose._resolve_resource_name(
                "proj", "net", {"external": True, "name": "corp_net"}, kind="network"
            ),
            ("corp_net", True),
        )
        self.assertEqual(
            compose._resolve_resource_name(
                "proj", "net", {"external": {"name": "legacy_net"}}, kind="network"
            ),
            ("legacy_net", True),
        )


# --------------------------------------------------------------------------- #
# End-to-end tests against the fake container binary
# --------------------------------------------------------------------------- #


class ComposeE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake = self.root / "container"
        self.fake.write_text(FAKE_CONTAINER)
        self.fake.chmod(0o755)
        self.state = self.root / "fake-state.json"
        self.project = self.root / "proj"
        self.project.mkdir()
        self.env = os.environ.copy()
        self.env.update(
            {
                "CONTAINER_DOCKER_SHIM_CONTAINER": str(self.fake),
                "FAKE_CONTAINER_STATE": str(self.state),
            }
        )
        # Keep project name deterministic regardless of the temp dir name.
        self.env["COMPOSE_PROJECT_NAME"] = "demo"

    def write_compose(self, body: str) -> None:
        (self.project / "docker-compose.yml").write_text(textwrap.dedent(body))

    def docker(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(DOCKER), *args],
            text=True,
            capture_output=True,
            env=self.env,
            cwd=str(self.project),
            check=False,
        )

    def load_state(self) -> dict:
        return json.loads(self.state.read_text())

    def clear_action_log(self) -> None:
        state = self.load_state()
        state["action_log"] = []
        self.state.write_text(json.dumps(state))

    def test_up_creates_labeled_containers_and_network(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                ports: ["8080:80"]
                depends_on: [db]
              db:
                image: postgres:16
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        names = set(state["containers"])
        self.assertEqual(names, {"demo-web-1", "demo-db-1"})
        for name in names:
            labels = state["containers"][name]["labels"]
            self.assertEqual(labels["com.docker.compose.project"], "demo")
        self.assertIn("demo_default", state["networks"])
        self.assertEqual(
            state["networks"]["demo_default"]["configuration"]["labels"][
                "com.docker.compose.project"
            ],
            "demo",
        )

    def test_up_injects_peer_hostnames(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        state = self.load_state()
        # Every container should have received a peer /etc/hosts append.
        hosts_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])]
        self.assertEqual(len(hosts_writes), 2)
        joined = " ".join(" ".join(e["cmd"]) for e in hosts_writes)
        self.assertIn("web", joined)
        self.assertIn("db", joined)

    def test_up_injects_host_docker_internal(self) -> None:
        # Multi-service /etc/hosts writes must also publish the host-gateway
        # aliases (Docker Desktop parity), pointing at the network gateway,
        # via rewrite (strip managed names, append fresh) so re-runs and
        # partial ups never duplicate or shadow entries.
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        state = self.load_state()
        hosts_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])]
        for entry in hosts_writes:
            script = " ".join(entry["cmd"])
            self.assertIn("192.168.65.1 host.docker.internal gateway.docker.internal", script)
            self.assertIn("grep -vE", script)  # replace semantics: strip managed names first

    def test_single_service_still_gets_host_gateway(self) -> None:
        # A lone service has no peers to resolve, but must still get
        # host.docker.internal — the old peers-only path skipped it entirely.
        self.write_compose(
            """
            services:
              solo:
                image: nginx:latest
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        state = self.load_state()
        hosts_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])]
        self.assertEqual(len(hosts_writes), 1)
        script = " ".join(hosts_writes[0]["cmd"])
        self.assertIn("host.docker.internal", script)
        # No peer line for itself (single service → no <ip> solo entry).
        self.assertNotIn(" solo", script)

    def test_dependent_service_boots_with_dependency_hosts(self) -> None:
        # web depends_on db: db starts first (topological order), so its IP is
        # known when web launches. The shim must wrap web's entrypoint so
        # /etc/hosts is written BEFORE the app runs — a fail-fast app dials its
        # database in its first millisecond, long before post-start `exec`
        # injection can land (and Apple container has no restart policies to
        # give it a second chance).
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                command: --flag on
                depends_on: [db]
              db:
                image: postgres:16
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        web = state["containers"]["demo-web-1"]
        db = state["containers"]["demo-db-1"]
        self.assertIsNone(db["entrypoint"])  # no dependencies -> not wrapped
        self.assertEqual(web["entrypoint"], "/bin/sh")
        self.assertEqual(web["cmd"][0], "-c")
        script = web["cmd"][1]
        self.assertIn("192.168.65.1 db", script)  # db started first -> first IP
        self.assertIn("host.docker.internal", script)
        self.assertIn('exec "$@"', script)
        # The real argv rides behind the script: image ENTRYPOINT (from
        # `image inspect`) + the compose command — string form shell-split,
        # never sh -c wrapped, replacing the image CMD.
        self.assertEqual(web["cmd"][2:], ["sh", "/entry", "--flag", "on"])

    def test_compose_dns_options_are_forwarded_to_container_run(self) -> None:
        self.write_compose(
            """
            services:
              resolver:
                image: nginx:latest
                dns: [1.1.1.1, 8.8.8.8]
                dns_search: [svc.local]
                dns_opt: [use-vc]
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        resolver = self.load_state()["containers"]["demo-resolver-1"]
        self.assertEqual(resolver["dns"], ["1.1.1.1", "8.8.8.8"])
        self.assertEqual(resolver["dns_search"], ["svc.local"])
        self.assertEqual(resolver["dns_opt"], ["use-vc"])

    def test_multi_network_injection_uses_shared_peer_addresses(self) -> None:
        # A service can put its Internet-facing network first for DNS/egress,
        # while private-only peers must still resolve it to the shared private
        # address. This mirrors Docker DNS behavior per receiver network.
        self.write_compose(
            """
            services:
              api:
                image: nginx:latest
                networks: [private]
              proxy:
                image: nginx:latest
                networks: [egress, private]
            networks:
              private:
                internal: true
              egress: {}
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        proxy_nets = state["containers"]["demo-proxy-1"]["status"]["networks"]
        proxy_egress_ip = next(
            n["ipv4Address"].split("/")[0]
            for n in proxy_nets
            if n["network"] == "demo_egress"
        )
        proxy_private_ip = next(
            n["ipv4Address"].split("/")[0]
            for n in proxy_nets
            if n["network"] == "demo_private"
        )
        hosts_writes = [
            entry
            for entry in state["exec_log"]
            if "/etc/hosts" in " ".join(entry["cmd"])
        ]
        by_target = {e["container"]: " ".join(e["cmd"]) for e in hosts_writes}
        self.assertIn(f"{proxy_private_ip} proxy", by_target["demo-api-1"])
        self.assertNotIn(f"{proxy_egress_ip} proxy", by_target["demo-api-1"])

    def test_boot_hosts_use_shared_dependency_network(self) -> None:
        # Boot-time dependency injection follows the dependent service's
        # declared networks, not the dependency's first network.
        self.write_compose(
            """
            services:
              api:
                image: nginx:latest
                depends_on: [proxy]
                networks: [private]
              proxy:
                image: nginx:latest
                networks: [egress, private]
            networks:
              private:
                internal: true
              egress: {}
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        proxy_nets = state["containers"]["demo-proxy-1"]["status"]["networks"]
        proxy_egress_ip = next(
            n["ipv4Address"].split("/")[0]
            for n in proxy_nets
            if n["network"] == "demo_egress"
        )
        proxy_private_ip = next(
            n["ipv4Address"].split("/")[0]
            for n in proxy_nets
            if n["network"] == "demo_private"
        )
        script = state["containers"]["demo-api-1"]["cmd"][1]
        self.assertIn(f"{proxy_private_ip} proxy", script)
        self.assertNotIn(f"{proxy_egress_ip} proxy", script)

    def test_partial_up_sees_whole_project_and_refreshes_peers(self) -> None:
        # `up -d web` after a full up: the recreated web (new IP) must still
        # learn db's name (peers come from the whole project, not the started
        # subset), and db must be re-injected with web's NEW address — the
        # resolver takes the first match, so stale lines must be replaced,
        # not shadowed. This is the exact failure that broke a live tunnel
        # sidecar restart (fresh container knew no peers at all).
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        result = self.docker("compose", "up", "-d", "web")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        web_ip = state["containers"]["demo-web-1"]["status"]["networks"][0]["ipv4Address"].split("/")[0]
        partial_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])][-2:]
        by_target = {e["container"]: " ".join(e["cmd"]) for e in partial_writes}
        self.assertIn("demo-web-1", by_target)
        self.assertIn("demo-db-1", by_target)
        self.assertIn(" db", by_target["demo-web-1"])       # fresh web knows db
        self.assertIn(f"{web_ip} web", by_target["demo-db-1"])  # db gets web's NEW ip

    def test_shell_less_image_gets_hosts_via_cp_fallback(self) -> None:
        # A distroless image (no /bin/sh — e.g. cloudflare/cloudflared) can't
        # take exec injection or the boot wrapper. The shim must fall back to
        # `container cp`: read /etc/hosts out, merge, write it back.
        self.write_compose(
            """
            services:
              edge:
                image: distroless/edge:latest
                x-shim-boot-hosts: false
                depends_on: [app]
              app:
                image: nginx:latest
            """
        )
        self.env["FAKE_NO_SHELL"] = "demo-edge-1"
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("could not write /etc/hosts", result.stderr)
        state = self.load_state()
        hosts = state["containers"]["demo-edge-1"]["files"]["/etc/hosts"]
        self.assertIn(" app", hosts)
        self.assertIn("host.docker.internal", hosts)
        # And the shelled peer still got plain exec injection.
        self.assertTrue(any(e["container"] == "demo-app-1" for e in state["exec_log"]))

    def test_boot_hosts_wrapper_can_be_opted_out(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [db]
                x-shim-boot-hosts: false
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        web = self.load_state()["containers"]["demo-web-1"]
        self.assertIsNone(web["entrypoint"])
        # Post-start injection still covers it.
        state = self.load_state()
        hosts_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])]
        self.assertTrue(any(e["container"] == "demo-web-1" for e in hosts_writes))

    def test_ps_reconstructs_from_labels(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.docker("compose", "up", "-d")
        ps = self.docker("compose", "ps")
        self.assertEqual(ps.returncode, 0, ps.stderr)
        self.assertIn("demo-web-1", ps.stdout)
        self.assertIn("web", ps.stdout)

    def test_down_removes_only_owned_resources(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            volumes:
              data: {}
            """
        )
        # Pre-existing foreign container must survive a down.
        subprocess.run(
            [str(self.fake), "run", "-d", "--name", "outsider", "busybox"],
            env=self.env, check=True, capture_output=True,
        )
        self.docker("compose", "up", "-d")
        down = self.docker("compose", "down")
        self.assertEqual(down.returncode, 0, down.stderr)
        state = self.load_state()
        self.assertIn("outsider", state["containers"])
        self.assertNotIn("demo-web-1", state["containers"])
        self.assertNotIn("demo_default", state["networks"])

    def test_down_v_removes_named_volumes(self) -> None:
        self.write_compose(
            """
            services:
              db:
                image: postgres:16
                volumes:
                  - data:/var/lib/postgresql/data
            volumes:
              data: {}
            """
        )
        self.docker("compose", "up", "-d")
        state = self.load_state()
        self.assertIn("demo_data", state["volumes"])
        self.docker("compose", "down", "-v")
        state = self.load_state()
        self.assertNotIn("demo_data", state["volumes"])

    def test_up_is_idempotent(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.docker("compose", "up", "-d")
        first = set(self.load_state()["containers"])
        self.docker("compose", "up", "-d")
        second = set(self.load_state()["containers"])
        self.assertEqual(first, second)  # no duplicate accumulation

    def test_ls_lists_projects(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.docker("compose", "up", "-d")
        ls = self.docker("compose", "ls")
        self.assertEqual(ls.returncode, 0, ls.stderr)
        self.assertIn("demo", ls.stdout)

    def test_pull_uses_compose_images_and_requires_the_file(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [db]
              db:
                image: postgres:16
              local:
                build: .
            """
        )
        result = self.docker("compose", "pull")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.load_state()["action_log"],
            [["pull", "postgres:16"], ["pull", "nginx:latest"]],
        )
        self.assertIn("has no image to pull", result.stderr)

        (self.project / "docker-compose.yml").unlink()
        missing = self.docker("compose", "pull")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no compose file found", missing.stderr)

    def test_lifecycle_uses_dependency_order(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [db]
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        self.clear_action_log()

        stopped = self.docker("compose", "stop", "--timeout=7")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(
            self.load_state()["action_log"],
            [["stop", "demo-web-1"], ["stop", "demo-db-1"]],
        )

        self.clear_action_log()
        started = self.docker("compose", "start")
        self.assertEqual(started.returncode, 0, started.stderr)
        started_actions = self.load_state()["action_log"]
        self.assertEqual(
            [action for action in started_actions if action[0] == "start"],
            [["start", "demo-db-1"], ["start", "demo-web-1"]],
        )
        self.assertEqual(
            len([action for action in started_actions if action[0] == "exec"]),
            2,
        )

        self.clear_action_log()
        restarted = self.docker("compose", "restart")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        restarted_actions = self.load_state()["action_log"]
        self.assertEqual(
            [
                action
                for action in restarted_actions
                if action[0] in {"stop", "start"}
            ],
            [
                ["stop", "demo-web-1"],
                ["stop", "demo-db-1"],
                ["start", "demo-db-1"],
                ["start", "demo-web-1"],
            ],
        )
        self.assertEqual(
            len([action for action in restarted_actions if action[0] == "exec"]),
            2,
        )

    def test_lifecycle_falls_back_to_stable_label_order_without_file(self) -> None:
        self.write_compose(
            """
            services:
              zeta:
                image: zeta:latest
              alpha:
                image: alpha:latest
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        (self.project / "docker-compose.yml").unlink()
        self.clear_action_log()

        self.assertEqual(self.docker("compose", "stop").returncode, 0)
        self.assertEqual(
            self.load_state()["action_log"],
            [["stop", "demo-zeta-1"], ["stop", "demo-alpha-1"]],
        )

        self.clear_action_log()
        self.assertEqual(self.docker("compose", "start").returncode, 0)
        started_actions = self.load_state()["action_log"]
        self.assertEqual(
            [action for action in started_actions if action[0] == "start"],
            [["start", "demo-alpha-1"], ["start", "demo-zeta-1"]],
        )
        self.assertEqual(
            len([action for action in started_actions if action[0] == "exec"]),
            2,
        )

    def test_exec_and_rm_reconstruct_membership_from_labels(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [db]
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        (self.project / "docker-compose.yml").unlink()
        self.clear_action_log()

        executed = self.docker(
            "compose", "exec", "-T", "--user", "1000", "web", "echo", "ok"
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(
            self.load_state()["action_log"],
            [["exec", "demo-web-1", "echo", "ok"]],
        )

        self.clear_action_log()
        removed = self.docker("compose", "rm", "-fs")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(
            self.load_state()["action_log"],
            [
                ["stop", "demo-web-1"],
                ["stop", "demo-db-1"],
                ["rm", "demo-web-1"],
                ["rm", "demo-db-1"],
            ],
        )
        self.assertEqual(self.load_state()["containers"], {})

    def test_scaled_service_state_is_rejected(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        state = self.load_state()
        duplicate = json.loads(json.dumps(state["containers"]["demo-web-1"]))
        duplicate["id"] = "demo-web-2"
        duplicate["name"] = "demo-web-2"
        duplicate["labels"]["com.docker.compose.container-number"] = "2"
        duplicate["configuration"]["id"] = "demo-web-2"
        duplicate["configuration"]["labels"][
            "com.docker.compose.container-number"
        ] = "2"
        state["containers"]["demo-web-2"] = duplicate
        self.state.write_text(json.dumps(state))

        result = self.docker("compose", "stop")
        self.assertEqual(result.returncode, 64)
        self.assertIn("scaling is not supported", result.stderr)

    def test_deferred_compose_features_warn_and_keep_one_service_container(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on:
                  db:
                    condition: service_healthy
                deploy:
                  replicas: 3
                networks:
                  default:
                    aliases: [frontend]
              db:
                image: postgres:16
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("deploy.replicas", result.stderr)
        self.assertIn("network aliases ignored", result.stderr)
        self.assertIn("depends_on conditions ignored", result.stderr)
        self.assertEqual(
            set(self.load_state()["containers"]),
            {"demo-web-1", "demo-db-1"},
        )

    def test_down_without_compose_file(self) -> None:
        # down must work from labels alone, even with no compose file present.
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.docker("compose", "up", "-d")
        (self.project / "docker-compose.yml").unlink()
        down = self.docker("compose", "down")
        self.assertEqual(down.returncode, 0, down.stderr)
        self.assertNotIn("demo-web-1", self.load_state()["containers"])

    def test_etc_hosts_injection_runs_as_root_and_preserves_errors(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.load_state()
        hosts_writes = [e for e in state["exec_log"] if "/etc/hosts" in " ".join(e["cmd"])]
        self.assertEqual(len(hosts_writes), 2)
        for entry in hosts_writes:
            self.assertEqual(entry["user"], "0")

        # Execute the real generated rewrite script against a temp file to verify
        # both normal rewrites and error propagation (no truncation on mktemp
        # failure and non-zero exit when /etc/hosts is not writable).
        script = hosts_writes[0]["cmd"][2]
        hosts_file = self.root / "fake-hosts"
        hosts_file.write_text("127.0.0.1 localhost\n192.168.65.99 db\n")
        rewritten_script = script.replace("/etc/hosts", str(hosts_file))
        ok = subprocess.run(["/bin/sh", "-c", rewritten_script], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        content = hosts_file.read_text()
        self.assertIn("127.0.0.1 localhost", content)
        self.assertNotIn("192.168.65.99 db", content)
        self.assertIn("host.docker.internal", content)

        # Read-only hosts file must exit non-zero (not masked by rm -f).
        hosts_file.chmod(0o444)
        try:
            ro = subprocess.run(["/bin/sh", "-c", rewritten_script], capture_output=True, text=True)
            self.assertNotEqual(ro.returncode, 0)
        finally:
            hosts_file.chmod(0o644)

        # Failing mktemp must abort before truncating /etc/hosts.
        before = hosts_file.read_text()
        fake_bin = self.root / "bad-mktemp-bin"
        fake_bin.mkdir()
        bad_mktemp = fake_bin / "mktemp"
        bad_mktemp.write_text("#!/bin/sh\nexit 1\n")
        bad_mktemp.chmod(0o755)
        bad_tmp = subprocess.run(
            ["/bin/sh", "-c", rewritten_script],
            env={**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad_tmp.returncode, 0)
        self.assertEqual(hosts_file.read_text(), before)

    def test_boot_hosts_script_applies_only_on_first_boot(self) -> None:
        from container_docker_shim.compose import _BOOT_HOSTS_SENTINEL, _boot_hosts_script

        hosts_file = self.root / "boot-hosts"
        sentinel = self.root / "boot-sentinel"
        hosts_file.write_text("127.0.0.1 localhost\n")
        script = (
            _boot_hosts_script(["192.168.65.2 db"])
            .replace("/etc/hosts", str(hosts_file))
            .replace(_BOOT_HOSTS_SENTINEL, str(sentinel))
        )

        # First boot: writes initial dependency IP and marks sentinel.
        first = subprocess.run(
            ["/bin/sh", "-c", script, "sh", "true"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("192.168.65.2 db", hosts_file.read_text())
        self.assertTrue(sentinel.exists())

        # Simulate Apple container regenerating /etc/hosts on stop+start:
        # second boot must not re-inject the stale creation-time IP.
        hosts_file.write_text("127.0.0.1 localhost\n")
        second = subprocess.run(
            ["/bin/sh", "-c", script, "sh", "true"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(hosts_file.read_text(), "127.0.0.1 localhost\n")

    def test_env_file_precedence_and_interpolated_booleans(self) -> None:
        (self.project / "base.env").write_text("FOO=from_base\nBAR=from_base\n")
        (self.project / "override.env").write_text("BAR=from_override\n")
        self.env["HOST_SECRET"] = "topsecret"
        self.env["RO_FLAG"] = "true"
        self.env["INIT_FLAG"] = "TRUE"
        self.env["BOOT_FLAG"] = "false"
        self.env["REPLICAS_NUM"] = "1"
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                read_only: ${RO_FLAG}
                init: ${INIT_FLAG}
                x-shim-boot-hosts: ${BOOT_FLAG}
                depends_on: [db]
                deploy:
                  replicas: ${REPLICAS_NUM}
                env_file:
                  - base.env
                  - path: override.env
                    required: true
                  - path: optional_missing.env
                    required: false
                environment:
                  BAR: from_env
                  EMPTY: ""
                  HOST_SECRET: null
              db:
                image: postgres:16
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("deploy.replicas", result.stderr)
        web = self.load_state()["containers"]["demo-web-1"]
        self.assertEqual(
            web["env"],
            ["FOO=from_base", "BAR=from_env", "EMPTY=", "HOST_SECRET"],
        )
        self.assertIn("--read-only", web["flags"])
        self.assertIn("--init", web["flags"])
        # x-shim-boot-hosts interpolated to "false" -> not wrapped
        self.assertIsNone(web["entrypoint"])

    def test_schema_ulimits_ports_volumes_tmpfs_and_shm_size(self) -> None:
        self.write_compose(
            """
            services:
              app:
                image: nginx:latest
                shm_size: 128mb
                ulimits:
                  nproc: 65535
                  nofile:
                    soft: 20000
                    hard: 40000
                ports:
                  - target: 80
                    published: 8080
                    host_ip: 127.0.0.1
                    protocol: tcp
                    mode: host
                tmpfs:
                  - /run:rw,size=64m
                volumes:
                  - type: bind
                    source: ./cfg
                    target: /etc/cfg
                    read_only: true
                  - type: volume
                    source: data
                    target: /var/data
                    read_only: true
                  - type: tmpfs
                    target: /cache
                    tmpfs:
                      size: 1000
            volumes:
              data: {}
            """
        )
        result = self.docker("compose", "up", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tmpfs mount options ignored", result.stderr)
        self.assertIn("long-syntax tmpfs sub-options ignored", result.stderr)
        app = self.load_state()["containers"]["demo-app-1"]
        self.assertEqual(app["shm_size"], "128M")
        self.assertEqual(app["ulimits"], ["nproc=65535", "nofile=20000:40000"])
        self.assertEqual(app["ports"], ["127.0.0.1:8080:80/tcp"])
        self.assertEqual(app["tmpfs"], ["/run", "/cache"])
        expected_cfg = str((self.project / "cfg").resolve())
        self.assertEqual(
            app["mounts"],
            [
                ["--mount", f"type=bind,source={expected_cfg},target=/etc/cfg,readonly"],
                ["--mount", "type=volume,source=demo_data,target=/var/data,readonly"],
            ],
        )

        # Empty tmpfs path and anonymous volume must fail with exit 64.
        self.write_compose(
            """
            services:
              app:
                image: nginx:latest
                tmpfs: [":size=64m"]
            """
        )
        bad_tmpfs = self.docker("compose", "up", "-d")
        self.assertEqual(bad_tmpfs.returncode, 64)

        self.write_compose(
            """
            services:
              app:
                image: nginx:latest
                volumes:
                  - type: volume
                    target: /anon
            """
        )
        bad_vol = self.docker("compose", "up", "-d")
        self.assertEqual(bad_vol.returncode, 64)

    def test_external_and_custom_named_networks_and_volumes(self) -> None:
        # Pre-create external network and external volume (no compose project label).
        subprocess.run(
            [str(self.fake), "network", "create", "corp_shared_net"],
            env=self.env, check=True, capture_output=True,
        )
        subprocess.run(
            [str(self.fake), "volume", "create", "corp_shared_vol"],
            env=self.env, check=True, capture_output=True,
        )
        self.write_compose(
            """
            services:
              app:
                image: nginx:latest
                networks: [extnet, customnet]
                volumes:
                  - extvol:/ext
                  - customvol:/custom
            networks:
              extnet:
                external: true
                name: corp_shared_net
              customnet:
                name: my_custom_net
                labels:
                  tier: app
            volumes:
              extvol:
                external:
                  name: corp_shared_vol
              customvol:
                name: my_custom_vol
                labels:
                  tier: data
            """
        )
        up = self.docker("compose", "up", "-d")
        self.assertEqual(up.returncode, 0, up.stderr)
        state = self.load_state()
        # No unused demo_default created because all selected services specify networks.
        self.assertNotIn("demo_default", state["networks"])
        self.assertIn("my_custom_net", state["networks"])
        self.assertEqual(
            state["networks"]["my_custom_net"]["configuration"]["labels"],
            {"com.docker.compose.project": "demo", "tier": "app"},
        )
        self.assertEqual(
            state["networks"]["corp_shared_net"]["configuration"]["labels"],
            {},
        )
        self.assertIn("my_custom_vol", state["volumes"])
        self.assertEqual(
            state["volumes"]["my_custom_vol"]["configuration"]["labels"],
            {"com.docker.compose.project": "demo", "tier": "data"},
        )
        self.assertEqual(
            state["volumes"]["corp_shared_vol"]["configuration"]["labels"],
            {},
        )

        # Down -v removes custom-named project resources but preserves external ones.
        down = self.docker("compose", "down", "-v")
        self.assertEqual(down.returncode, 0, down.stderr)
        state = self.load_state()
        self.assertNotIn("my_custom_net", state["networks"])
        self.assertNotIn("my_custom_vol", state["volumes"])
        self.assertIn("corp_shared_net", state["networks"])
        self.assertIn("corp_shared_vol", state["volumes"])

    def test_build_args_list_target_platforms_labels_and_warnings(self) -> None:
        self.write_compose(
            """
            services:
              app:
                build:
                  context: .
                  dockerfile: Dockerfile.prod
                  target: runtime
                  platforms:
                    - linux/arm64
                    - linux/amd64
                  labels:
                    org.example.app: demo
                  args:
                    - VERSION=1.2.3
                    - ENV=prod
                  cache_from:
                    - type=registry,ref=example/cache
            """
        )
        res = self.docker("compose", "build")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("build.cache_from", res.stderr)
        build_args = self.load_state()["build_log"][0]
        self.assertIn("--target", build_args)
        self.assertIn("runtime", build_args)
        self.assertEqual(build_args.count("--platform"), 2)
        self.assertIn("org.example.app=demo", build_args)
        self.assertIn("VERSION=1.2.3", build_args)
        self.assertIn("ENV=prod", build_args)

        # Unknown build subkey fails exit 64.
        self.write_compose(
            """
            services:
              app:
                build:
                  context: .
                  bogus_opt: true
            """
        )
        bad = self.docker("compose", "build")
        self.assertEqual(bad.returncode, 64)

    def test_allowlist_validation_and_warnings(self) -> None:
        for body in (
            "include:\n  - other.yml\nservices:\n  a:\n    image: x\n",
            "servcies:\n  a:\n    image: x\n",
            "services:\n  a:\n    image: x\n    network_mode: host\n",
            "services:\n  a:\n    image: x\n    profiles: [debug]\n",
            "services:\n  a:\n    imge: nginx\n",
        ):
            with self.subTest(body=body):
                self.write_compose(body)
                res = self.docker("compose", "config")
                self.assertEqual(res.returncode, 64, res.stderr)

        # Known unsupported keys warn once per service and succeed.
        self.write_compose(
            """
            version: "3.9"
            secrets:
              my_secret: {}
            services:
              a:
                image: nginx:latest
                logging:
                  driver: json-file
                expose: ["80"]
                stop_signal: SIGTERM
                x-custom: ok
            """
        )
        res = self.docker("compose", "up", "-d")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("'secrets' ignored", res.stderr)
        self.assertIn("'logging' ignored", res.stderr)
        self.assertIn("'expose' ignored", res.stderr)
        self.assertIn("'stop_signal' ignored", res.stderr)

    def test_cli_dispatch_contract_fixes(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:${TAG:-latest}
            """
        )
        # config and ls reject flags and positionals with exit 64
        self.assertEqual(self.docker("compose", "config", "--bogus").returncode, 64)
        self.assertEqual(self.docker("compose", "config", "extra").returncode, 64)
        self.assertEqual(self.docker("compose", "ls", "--bogus").returncode, 64)
        self.assertEqual(self.docker("compose", "ls", "extra").returncode, 64)

        # Multiple -f / --file rejected with exit 64
        multi_f = self.docker("compose", "-f", "docker-compose.yml", "-f", "other.yml", "config")
        self.assertEqual(multi_f.returncode, 64)

        # Inline --env-file=PATH and --project-directory=DIR
        custom_env = self.root / "custom.env"
        custom_env.write_text("TAG=1.27\n")
        cfg = self.docker(
            "compose",
            f"--project-directory={self.project}",
            f"--env-file={custom_env}",
            "config",
        )
        self.assertEqual(cfg.returncode, 0, cfg.stderr)
        self.assertIn("nginx:1.27", cfg.stdout)

        # Missing explicit --env-file fails exit 1
        missing_env = self.docker("compose", "--env-file=missing.env", "config")
        self.assertEqual(missing_env.returncode, 1)

        # resolved_name() must NOT swallow broken YAML when COMPOSE_PROJECT_NAME is unset
        no_proj_env = {k: v for k, v in self.env.items() if k != "COMPOSE_PROJECT_NAME"}
        (self.project / "docker-compose.yml").write_text("services:\n\tbad_tab: 1\n")
        broken_ps = subprocess.run(
            [sys.executable, str(DOCKER), "compose", "ps"],
            text=True,
            capture_output=True,
            env=no_proj_env,
            cwd=str(self.project),
            check=False,
        )
        self.assertEqual(broken_ps.returncode, 64)

    def test_unknown_service_names_rejected_across_verbs(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        for cmd in (
            ("compose", "up", "-d", "web", "bogus"),
            ("compose", "build", "bogus"),
            ("compose", "down", "bogus"),
            ("compose", "logs", "bogus"),
        ):
            with self.subTest(cmd=cmd):
                res = self.docker(*cmd)
                self.assertEqual(res.returncode, 1, res.stderr)

        # Without compose file, down bogus must also fail exit 1 against labeled containers.
        (self.project / "docker-compose.yml").unlink()
        res_nofile = self.docker("compose", "down", "bogus")
        self.assertEqual(res_nofile.returncode, 1)

    def test_up_preflight_preserves_existing_containers_on_failure_and_propagates_rm_error(self) -> None:
        self.write_compose(
            """
            services:
              app:
                image: app:v1
                build: .
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        self.assertIn("demo-app-1", self.load_state()["containers"])

        # Build failure during `up --build` must NOT remove existing container!
        self.env["FAKE_BUILD_FAIL"] = "1"
        try:
            failed_build = self.docker("compose", "up", "-d", "--build")
            self.assertNotEqual(failed_build.returncode, 0)
            self.assertIn("demo-app-1", self.load_state()["containers"])
        finally:
            self.env.pop("FAKE_BUILD_FAIL", None)

        # Missing external network must NOT remove existing container!
        self.write_compose(
            """
            services:
              app:
                image: app:v1
                networks: [missing_ext]
            networks:
              missing_ext:
                external: true
            """
        )
        missing_ext = self.docker("compose", "up", "-d")
        self.assertEqual(missing_ext.returncode, 1)
        self.assertIn("demo-app-1", self.load_state()["containers"])

        # Failing rm during recreate must propagate non-zero exit code.
        self.write_compose(
            """
            services:
              app:
                image: app:v1
            """
        )
        self.env["FAKE_RM_FAIL"] = "demo-app-1"
        try:
            rm_fail = self.docker("compose", "up", "-d")
            self.assertNotEqual(rm_fail.returncode, 0)
        finally:
            self.env.pop("FAKE_RM_FAIL", None)

    def test_down_uses_reverse_dependency_order(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [api]
              api:
                image: api:latest
                depends_on: [db]
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        self.clear_action_log()
        down = self.docker("compose", "down")
        self.assertEqual(down.returncode, 0, down.stderr)
        removed = [
            action[1]
            for action in self.load_state()["action_log"]
            if action[0] == "rm"
        ]
        self.assertEqual(removed, ["demo-web-1", "demo-api-1", "demo-db-1"])

    def test_exec_auto_detects_non_tty_and_keeps_interactive(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        # Running under capture_output=True has non-TTY stdin/stdout -> omits -t, keeps -i.
        res = self.docker("compose", "exec", "web", "echo", "hi")
        self.assertEqual(res.returncode, 0, res.stderr)
        last = self.load_state()["exec_log"][-1]
        self.assertIn("-i", last["flags"])
        self.assertNotIn("-t", last["flags"])

        # Detached exec passes --detach and neither -i nor -t.
        det = self.docker("compose", "exec", "-d", "web", "true")
        self.assertEqual(det.returncode, 0, det.stderr)
        last_det = self.load_state()["exec_log"][-1]
        self.assertIn("--detach", last_det["flags"])
        self.assertNotIn("-i", last_det["flags"])
        self.assertNotIn("-t", last_det["flags"])

    def test_stream_logs_cleans_up_children_on_sigint(self) -> None:
        import signal
        import time

        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        stream_env = {**self.env, "FAKE_LOGS_STREAM": "1"}
        proc = subprocess.Popen(
            [sys.executable, str(DOCKER), "compose", "logs", "-f"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=stream_env,
            cwd=str(self.project),
        )
        assert proc.stdout is not None
        # Wait for at least one streamed line so child processes are active.
        line = proc.stdout.readline()
        self.assertIn("| line from demo-", line)
        time.sleep(0.1)
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 130)

    def test_stream_logs_sigterm_binary_newline_and_exit_code(self) -> None:
        import signal
        import time

        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)

        # SIGTERM terminates children cleanly and exits 143.
        stream_env = {**self.env, "FAKE_LOGS_STREAM": "1"}
        proc = subprocess.Popen(
            [sys.executable, str(DOCKER), "compose", "logs", "-f"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=stream_env,
            cwd=str(self.project),
        )
        assert proc.stdout is not None
        line = proc.stdout.readline()
        self.assertIn("| line from demo-", line)
        time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 143)

        # Non-UTF-8 bytes + missing trailing newline + non-zero child exit code.
        bin_env = {**self.env, "FAKE_LOGS_BINARY_FAIL": "1"}
        res = subprocess.run(
            [sys.executable, str(DOCKER), "compose", "logs", "-f"],
            capture_output=True,
            text=True,
            env=bin_env,
            cwd=str(self.project),
            check=False,
        )
        self.assertEqual(res.returncode, 7)
        lines = res.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("demo-web-1" in l for l in lines))
        self.assertTrue(any("demo-db-1" in l for l in lines))

    def test_stream_logs_broken_pipe_returns_141(self) -> None:
        import io
        from unittest import mock

        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
              db:
                image: postgres:16
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)

        class _BrokenStdout(io.StringIO):
            def write(self, s: str) -> int:
                raise BrokenPipeError("broken pipe")

        prev_bin = os.environ.get("CONTAINER_DOCKER_SHIM_CONTAINER")
        prev_stream = os.environ.get("FAKE_LOGS_STREAM")
        prev_state = os.environ.get("FAKE_CONTAINER_STATE")
        os.environ["CONTAINER_DOCKER_SHIM_CONTAINER"] = str(self.fake)
        os.environ["FAKE_LOGS_STREAM"] = "1"
        os.environ["FAKE_CONTAINER_STATE"] = str(self.state)
        try:
            with mock.patch.object(sys, "stdout", _BrokenStdout()):
                rc = compose._stream_logs(
                    None,
                    [compose._Stub("web", "demo-web-1"), compose._Stub("db", "demo-db-1")],
                    follow=True,
                )
        finally:
            for key, val in (
                ("CONTAINER_DOCKER_SHIM_CONTAINER", prev_bin),
                ("FAKE_LOGS_STREAM", prev_stream),
                ("FAKE_CONTAINER_STATE", prev_state),
            ):
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
        self.assertEqual(rc, 141)

    def test_down_skips_external_resources_even_when_project_labeled(self) -> None:
        # Pre-create an external network and volume that happen to carry the
        # project label; `down -v` with definition must still skip them.
        subprocess.run(
            [
                str(self.fake), "network", "create",
                "--label", "com.docker.compose.project=demo",
                "shared_labeled_net",
            ],
            env=self.env, check=True, capture_output=True,
        )
        subprocess.run(
            [
                str(self.fake), "volume", "create",
                "--label", "com.docker.compose.project=demo",
                "shared_labeled_vol",
            ],
            env=self.env, check=True, capture_output=True,
        )
        self.write_compose(
            """
            services:
              app:
                image: nginx:latest
                networks: [extnet]
                volumes:
                  - extvol:/data
            networks:
              extnet:
                external: true
                name: shared_labeled_net
            volumes:
              extvol:
                external: true
                name: shared_labeled_vol
            """
        )
        self.assertEqual(self.docker("compose", "up", "-d").returncode, 0)
        down = self.docker("compose", "down", "-v")
        self.assertEqual(down.returncode, 0, down.stderr)
        state = self.load_state()
        self.assertIn("shared_labeled_net", state["networks"])
        self.assertIn("shared_labeled_vol", state["volumes"])

    def test_up_preflight_invalid_command_conflict_flags_and_reverse_recreate(self) -> None:
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                depends_on: [db]
                x-shim-boot-hosts: null
                pull_policy: always
                links: [db]
                group_add: [wheel]
                ipc: host
                pid: host
                oom_score_adj: -500
                cpu_shares: 512
                runtime: runc
              db:
                image: postgres:16
            """
        )
        up = self.docker("compose", "up", "-d")
        self.assertEqual(up.returncode, 0, up.stderr)
        self.assertIn("'pull_policy' ignored", up.stderr)
        self.assertIn("'runtime' ignored", up.stderr)
        # x-shim-boot-hosts: null preserves default True -> boot wrapper active
        self.assertEqual(self.load_state()["containers"]["demo-web-1"]["entrypoint"], "/bin/sh")

        # Conflicting --build --no-build fails exit 64.
        conflict = self.docker("compose", "up", "-d", "--build", "--no-build")
        self.assertEqual(conflict.returncode, 64)

        # Recreating removes existing containers in reverse dependency order (web before db).
        self.clear_action_log()
        reup = self.docker("compose", "up", "-d")
        self.assertEqual(reup.returncode, 0, reup.stderr)
        removed = [
            action[1]
            for action in self.load_state()["action_log"]
            if action[0] == "rm"
        ]
        self.assertEqual(removed, ["demo-web-1", "demo-db-1"])

        # Unterminated shell quote in command fails exit 64 BEFORE removing running containers.
        self.write_compose(
            """
            services:
              web:
                image: nginx:latest
                command: 'echo "unterminated'
              db:
                image: postgres:16
            """
        )
        bad_cmd = self.docker("compose", "up", "-d")
        self.assertEqual(bad_cmd.returncode, 64)
        self.assertEqual(
            set(self.load_state()["containers"]),
            {"demo-web-1", "demo-db-1"},
        )


if __name__ == "__main__":
    unittest.main()
