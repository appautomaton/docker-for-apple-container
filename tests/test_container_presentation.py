from __future__ import annotations

import json
from pathlib import Path

import test_cli


class ContainerPresentationTests(test_cli.ShimCLITestCase):
    """Docker container inspect, list, filter, and port presentation."""

    def run_model(self) -> None:
        result = self.docker(
            "run",
            "-d",
            "--name",
            "model",
            "--label",
            "role=api",
            "-e",
            "APP_ENV=production",
            "-w",
            "/app",
            "-u",
            "1000:1000",
            "--cpus",
            "2",
            "--memory",
            "512m",
            "--read-only",
            "--init",
            "--cap-add",
            "NET_BIND_SERVICE",
            "--cap-drop",
            "ALL",
            "--shm-size",
            "64m",
            "--dns",
            "1.1.1.1",
            "--dns-search",
            "svc.local",
            "--dns-option",
            "use-vc",
            "-v",
            "/host:/data:ro",
            "-p",
            "127.0.0.1:8080:80/tcp",
            "--network",
            "private",
            "alpine",
            "python",
            "app.py",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_container_inspect_maps_verified_apple_fields(self) -> None:
        self.run_model()
        result = self.docker("inspect", "model")
        self.assertEqual(result.returncode, 0, result.stderr)
        [obj] = json.loads(result.stdout)

        self.assertEqual(obj["Path"], "python")
        self.assertEqual(obj["Args"], ["app.py"])
        self.assertEqual(obj["Platform"], "linux")
        self.assertEqual(obj["Config"]["Env"], ["APP_ENV=production"])
        self.assertEqual(obj["Config"]["WorkingDir"], "/app")
        self.assertEqual(obj["Config"]["User"], "1000:1000")
        self.assertEqual(obj["HostConfig"]["Memory"], 512 * 1024**2)
        self.assertEqual(obj["HostConfig"]["NanoCpus"], 2_000_000_000)
        self.assertEqual(obj["HostConfig"]["ReadonlyRootfs"], True)
        self.assertEqual(obj["HostConfig"]["Init"], True)
        self.assertEqual(obj["HostConfig"]["CapAdd"], ["NET_BIND_SERVICE"])
        self.assertEqual(obj["HostConfig"]["CapDrop"], ["ALL"])
        self.assertEqual(obj["HostConfig"]["Dns"], ["1.1.1.1"])
        self.assertEqual(obj["HostConfig"]["DnsSearch"], ["svc.local"])
        self.assertEqual(obj["HostConfig"]["DnsOptions"], ["use-vc"])
        self.assertEqual(
            obj["NetworkSettings"]["Ports"]["80/tcp"],
            [{"HostIp": "127.0.0.1", "HostPort": "8080"}],
        )
        self.assertEqual(
            obj["Mounts"][0],
            {
                "Type": "bind",
                "Name": "",
                "Source": "/host",
                "Destination": "/data",
                "Driver": "",
                "Mode": "ro",
                "RW": False,
                "Propagation": "",
            },
        )

    def test_ps_uses_docker_fields_and_json(self) -> None:
        self.run_model()
        formatted = self.docker(
            "ps",
            "--format",
            "{{.Names}}|{{.Command}}|{{.Ports}}|{{.Mounts}}|{{.Networks}}",
        )
        self.assertEqual(formatted.returncode, 0, formatted.stderr)
        self.assertEqual(
            formatted.stdout.strip(),
            'model|"python app.py"|127.0.0.1:8080->80/tcp|/host|private',
        )

        default = self.docker("ps")
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual(
            default.stdout.splitlines()[0],
            "CONTAINER ID\tIMAGE\tCOMMAND\tCREATED\tSTATUS\tPORTS\tNAMES",
        )

        json_rows = self.docker("ps", "--format=json")
        self.assertEqual(json_rows.returncode, 0, json_rows.stderr)
        row = json.loads(json_rows.stdout)
        self.assertEqual(row["Names"], "model")
        self.assertEqual(row["Labels"], "role=api")

    def test_ps_filters_use_apple_configuration(self) -> None:
        self.run_model()
        filters = (
            "ancestor=alpine",
            "network=private",
            "volume=/host",
            "volume=/data",
        )
        for filt in filters:
            with self.subTest(filt=filt):
                result = self.docker(
                    "ps", "--filter", filt, "--format", "{{.ID}}"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "model")

        unsupported = self.docker("ps", "--filter", "health=healthy")
        self.assertEqual(unsupported.returncode, 64)
        self.assertIn("unsupported docker ps filter", unsupported.stderr)

    def test_ps_filter_or_and_regex_and_ancestor_short_id(self) -> None:
        self.run_model()
        r2 = self.docker(
            "run",
            "-d",
            "--name",
            "worker-1",
            "--label",
            "role=worker",
            "--label",
            "tier=core",
            "--network",
            "backend",
            "-v",
            "workvol:/work",
            "nginx:1.25",
            "sleep",
            "infinity",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        r3 = self.docker(
            "create",
            "--name",
            "worker-2",
            "--label",
            "role=worker",
            "alpine:3.19",
            "true",
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)

        # Repeated label= filters are AND-ed.
        both_labels = self.docker(
            "ps",
            "-a",
            "-q",
            "--filter",
            "label=role=worker",
            "--filter",
            "label=tier=core",
        )
        self.assertEqual(both_labels.returncode, 0, both_labels.stderr)
        self.assertEqual(both_labels.stdout.splitlines(), ["worker-1"])

        # Repeated status= filters are OR-ed.
        or_status = self.docker(
            "ps",
            "-a",
            "-q",
            "--filter",
            "status=running",
            "--filter",
            "status=exited",
        )
        self.assertEqual(or_status.returncode, 0, or_status.stderr)
        self.assertEqual(
            set(or_status.stdout.splitlines()), {"model", "worker-1", "worker-2"}
        )

        # Repeated name= filters are OR-ed and support regex with or without leading '/'.
        regex_exact = self.docker("ps", "-a", "-q", "-f", "name=^model$")
        self.assertEqual(regex_exact.returncode, 0, regex_exact.stderr)
        self.assertEqual(regex_exact.stdout.splitlines(), ["model"])

        regex_slash = self.docker("ps", "-a", "-q", "-f", "name=^/model$")
        self.assertEqual(regex_slash.returncode, 0, regex_slash.stderr)
        self.assertEqual(regex_slash.stdout.splitlines(), ["model"])

        or_names = self.docker(
            "ps", "-a", "-q", "-f", "name=^model$", "-f", "name=worker-2$"
        )
        self.assertEqual(or_names.returncode, 0, or_names.stderr)
        self.assertEqual(
            set(or_names.stdout.splitlines()), {"model", "worker-2"}
        )

        # Repeated id=, network=, volume= are OR-ed; distinct keys are AND-ed.
        or_ids = self.docker(
            "ps", "-a", "-q", "-f", "id=model", "-f", "id=worker-1"
        )
        self.assertEqual(or_ids.returncode, 0, or_ids.stderr)
        self.assertEqual(set(or_ids.stdout.splitlines()), {"model", "worker-1"})

        or_nets = self.docker(
            "ps", "-a", "-q", "-f", "network=private", "-f", "network=backend"
        )
        self.assertEqual(or_nets.returncode, 0, or_nets.stderr)
        self.assertEqual(set(or_nets.stdout.splitlines()), {"model", "worker-1"})

        or_vols = self.docker(
            "ps", "-a", "-q", "-f", "volume=/data", "-f", "volume=workvol"
        )
        self.assertEqual(or_vols.returncode, 0, or_vols.stderr)
        self.assertEqual(set(or_vols.stdout.splitlines()), {"model", "worker-1"})

        and_keys = self.docker(
            "ps",
            "-a",
            "-q",
            "-f",
            "status=running",
            "-f",
            "status=exited",
            "-f",
            "name=worker",
            "-f",
            "label=tier=core",
        )
        self.assertEqual(and_keys.returncode, 0, and_keys.stderr)
        self.assertEqual(and_keys.stdout.splitlines(), ["worker-1"])

        # Give each container a distinct image digest so ancestor ID prefix matching is selective.
        state_path = Path(self.env["FAKE_CONTAINER_STATE"])
        state = json.loads(state_path.read_text())
        state["containers"]["model"]["configuration"]["image"]["descriptor"]["digest"] = (
            "sha256:" + "a" * 64
        )
        state["containers"]["worker-1"]["configuration"]["image"]["descriptor"]["digest"] = (
            "sha256:" + "b" * 64
        )
        state["containers"]["worker-2"]["configuration"]["image"]["descriptor"]["digest"] = (
            "sha256:" + "c" * 64
        )
        state_path.write_text(json.dumps(state))

        # ancestor= matches repository:tag, exact image, short 12-char ID, sha256: prefix, and ORs repeats.
        anc_latest = self.docker(
            "ps", "-a", "-q", "-f", "ancestor=alpine:latest"
        )
        self.assertEqual(anc_latest.returncode, 0, anc_latest.stderr)
        self.assertEqual(anc_latest.stdout.splitlines(), ["model"])

        anc_or = self.docker(
            "ps",
            "-a",
            "-q",
            "-f",
            "ancestor=nginx:1.25",
            "-f",
            "ancestor=alpine:3.19",
        )
        self.assertEqual(anc_or.returncode, 0, anc_or.stderr)
        self.assertEqual(
            set(anc_or.stdout.splitlines()), {"worker-1", "worker-2"}
        )

        anc_short_id = self.docker(
            "ps", "-a", "-q", "-f", "ancestor=" + ("a" * 12)
        )
        self.assertEqual(anc_short_id.returncode, 0, anc_short_id.stderr)
        self.assertEqual(anc_short_id.stdout.splitlines(), ["model"])

        anc_sha_prefix = self.docker(
            "ps", "-a", "-q", "-f", "ancestor=sha256:bbbb"
        )
        self.assertEqual(anc_sha_prefix.returncode, 0, anc_sha_prefix.stderr)
        self.assertEqual(anc_sha_prefix.stdout.splitlines(), ["worker-1"])

        # Negative cases: overly short / non-hex ancestor values and empty volume= must not false-match.
        for non_matching in (
            "ancestor=s",
            "ancestor=sha256:",
            "ancestor=a",
            "ancestor=db",
            "volume=",
        ):
            with self.subTest(non_matching=non_matching):
                empty = self.docker("ps", "-a", "-q", "-f", non_matching)
                self.assertEqual(empty.returncode, 0, empty.stderr)
                self.assertEqual(empty.stdout.strip(), "")

    def test_ps_invalid_name_regex_fails_fast_with_zero_containers(self) -> None:
        self.clear_container_calls()
        res = self.docker("ps", "-a", "--filter", "name=[unclosed")
        self.assertEqual(res.returncode, 64)
        self.assertIn("invalid docker ps name filter regex", res.stderr)
        self.assertEqual(self.container_calls(), [])

    def test_ps_quiet_overrides_format_including_table(self) -> None:
        self.run_model()
        res = self.docker("ps", "-aq", "--format", "table {{.ID}}\t{{.Names}}")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["model"])

    def test_port_lists_all_or_one_published_port(self) -> None:
        self.run_model()
        all_ports = self.docker("port", "model")
        self.assertEqual(all_ports.returncode, 0, all_ports.stderr)
        self.assertEqual(all_ports.stdout.strip(), "80/tcp -> 127.0.0.1:8080")

        one = self.docker("container", "port", "model", "80")
        self.assertEqual(one.returncode, 0, one.stderr)
        self.assertEqual(one.stdout.strip(), "127.0.0.1:8080")

        missing = self.docker("port", "model", "443/tcp")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no published port 443/tcp", missing.stderr)


if __name__ == "__main__":
    import unittest

    unittest.main()
