from __future__ import annotations

import json
import platform

import test_cli


class ImagePresentationTests(test_cli.ShimCLITestCase):
    """Docker image output backed by Apple image JSON.

    Docker behavior references:
    https://docs.docker.com/reference/cli/docker/image/inspect/
    https://docs.docker.com/reference/cli/docker/image/ls/
    """

    def test_image_commands_reject_non_array_runtime_schemas(self) -> None:
        self.docker("create", "--name", "fixture", "alpine", "true")
        for payload in [{"images": []}, {"items": []}, ["invalid"]]:
            self.update_fake_state(image_payload=payload)
            for command in [("images",), ("image", "inspect", "alpine")]:
                with self.subTest(payload=payload, command=command):
                    result = self.docker(*command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("expected", result.stderr)

    def test_image_inspect_default_is_docker_shaped(self) -> None:
        result = self.docker("image", "inspect", "example/app:1.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        [obj] = json.loads(result.stdout)

        self.assertEqual(obj["Id"], "sha256:" + "b" * 64)
        self.assertEqual(obj["RepoTags"], ["example/app:1.0"])
        self.assertEqual(
            obj["RepoDigests"], ["example/app@sha256:" + "b" * 64]
        )
        self.assertEqual(obj["Created"], "2026-01-02T03:04:05Z")
        self.assertEqual(obj["Size"], 12345678)
        expected_arch = (
            "arm64"
            if platform.machine().lower() in ("arm64", "aarch64")
            else "amd64"
        )
        self.assertEqual(obj["Architecture"], expected_arch)
        self.assertEqual(obj["Os"], "linux")
        self.assertEqual(obj["Config"]["Entrypoint"], ["docker-entrypoint.sh"])
        self.assertEqual(obj["Config"]["Cmd"], ["serve"])
        self.assertEqual(obj["Config"]["WorkingDir"], "/app")
        self.assertEqual(obj["RootFS"]["Layers"], ["sha256:" + "f" * 64])

    def test_image_inspect_formats_multiple_images_in_order(self) -> None:
        result = self.docker(
            "image",
            "inspect",
            "-f",
            "{{.RepoTags}}",
            "example/app:1.0",
            "example/multi:latest",
        )
        self.assertEqual(result.returncode, 64)
        self.assertEqual(result.stdout, "")
        self.assertIn("use '{{json .RepoTags}}'", result.stderr)

        rendered = self.docker(
            "image",
            "inspect",
            "--format",
            "{{json .RepoTags}}",
            "example/app:1.0",
            "example/multi:latest",
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertEqual(
            rendered.stdout.splitlines(),
            ['["example/app:1.0"]', '["example/multi:latest"]'],
        )

    def test_image_inspect_platform_and_format_aliases(self) -> None:
        commands = (
            ("-f", "{{json .Config.Entrypoint}}"),
            ("-f={{json .Config.Entrypoint}}",),
            ("--format={{json .Config.Entrypoint}}",),
        )
        for format_args in commands:
            with self.subTest(format_args=format_args):
                result = self.docker(
                    "image",
                    "inspect",
                    "--platform",
                    "linux/amd64",
                    *format_args,
                    "example/multi:latest",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), '["/amd64-entrypoint"]')

        missing = self.docker(
            "image",
            "inspect",
            "--platform=linux/s390x",
            "example/multi:latest",
        )
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no platform matching linux/s390x", missing.stderr)

    def test_image_inspect_json_format_prints_one_object_per_image(self) -> None:
        result = self.docker(
            "image",
            "inspect",
            "--format=json",
            "example/app:1.0",
            "example/multi:latest",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(
            [obj["RepoTags"][0] for obj in objects],
            ["example/app:1.0", "example/multi:latest"],
        )

    def test_image_list_default_quiet_format_and_digests(self) -> None:
        default = self.docker("images")
        self.assertEqual(default.returncode, 0, default.stderr)
        lines = default.stdout.splitlines()
        self.assertEqual(lines[0], "REPOSITORY\tTAG\tIMAGE ID\tCREATED\tSIZE")
        self.assertIn("example/app\t1.0\tbbbbbbbbbbbb", lines[1])

        quiet = self.docker("image", "ls", "--quiet")
        self.assertEqual(quiet.returncode, 0, quiet.stderr)
        self.assertEqual(quiet.stdout.splitlines(), ["bbbbbbbbbbbb", "cccccccccccc"])

        formatted = self.docker(
            "images", "--format", "{{.Repository}}:{{.Tag}} {{.Size}}"
        )
        self.assertEqual(formatted.returncode, 0, formatted.stderr)
        self.assertEqual(
            formatted.stdout.splitlines(),
            ["example/app:1.0 12.3MB", "example/multi:latest 12.3MB"],
        )

        digests = self.docker("images", "--digests", "--no-trunc")
        self.assertEqual(digests.returncode, 0, digests.stderr)
        self.assertEqual(
            digests.stdout.splitlines()[0],
            "REPOSITORY\tTAG\tDIGEST\tIMAGE ID\tCREATED\tSIZE",
        )
        self.assertIn("sha256:" + "b" * 64, digests.stdout)

    def test_image_list_json_and_unsupported_fields(self) -> None:
        result = self.docker("images", "--format=json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(rows[0]["Repository"], "example/app")
        self.assertEqual(rows[0]["Tag"], "1.0")

        unsupported = self.docker("images", "--format", "{{.Containers}}")
        self.assertEqual(unsupported.returncode, 64)
        self.assertEqual(unsupported.stdout, "")
        self.assertIn("unsupported image list field: .Containers", unsupported.stderr)

    def test_image_list_quiet_overrides_format_including_table(self) -> None:
        result = self.docker("images", "-q", "--format", "table {{.Repository}}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["bbbbbbbbbbbb", "cccccccccccc"])

    def test_image_json_validation_rejects_malformed_payloads_without_leaks(self) -> None:
        self.docker("create", "--name", "fixture", "alpine", "true")
        valid_base = {
            "id": "sha256:" + "b" * 64,
            "configuration": {
                "name": "example/app:1.0",
                "creationDate": "2026-01-02T03:04:05Z",
                "descriptor": {
                    "digest": "sha256:" + "b" * 64,
                    "size": 100,
                },
            },
            "variants": [
                {
                    "platform": {"os": "linux", "architecture": "arm64"},
                    "size": 100,
                    "config": {
                        "architecture": "arm64",
                        "os": "linux",
                        "created": "2026-01-02T03:04:05Z",
                        "config": {
                            "Entrypoint": ["/bin/sh"],
                            "Cmd": ["-c", "true"],
                            "Env": ["A=1"],
                            "WorkingDir": "/",
                            "User": "0",
                            "Labels": {"k": "v"},
                        },
                        "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "f" * 64]},
                    },
                }
            ],
        }

        def mutated(mutate_fn: object) -> list[dict[str, object]]:
            clone = json.loads(json.dumps(valid_base))
            assert callable(mutate_fn)
            mutate_fn(clone)
            return [clone]

        # Empty name "" is allowed (<none>) and empty variants [] works without --platform.
        empty_name_empty_variants = mutated(
            lambda d: (
                d["configuration"].update({"name": "", "creationDate": None}),
                d.update({"variants": []}),
            )
        )
        self.update_fake_state(image_payload=empty_name_empty_variants)
        ls_none = self.docker("images", "--format=json")
        self.assertEqual(ls_none.returncode, 0, ls_none.stderr)
        row = json.loads(ls_none.stdout)
        self.assertEqual(row["Repository"], "<none>")
        self.assertEqual(row["Tag"], "<none>")

        insp_empty = self.docker("image", "inspect", "example/app:1.0")
        self.assertEqual(insp_empty.returncode, 0, insp_empty.stderr)
        [insp_obj] = json.loads(insp_empty.stdout)
        self.assertEqual(insp_obj["RepoTags"], [])

        # Empty variants with --platform must fail clearly with exit 1.
        insp_plat = self.docker(
            "image", "inspect", "--platform", "linux/arm64", "example/app:1.0"
        )
        self.assertEqual(insp_plat.returncode, 1)
        self.assertIn("no platform matching linux/arm64", insp_plat.stderr)

        secret = "TOP-SECRET-VALUE"
        bad_common = (
            ("missing_configuration", mutated(lambda d: d.pop("configuration"))),
            ("bad_configuration", mutated(lambda d: d.update({"configuration": secret}))),
            ("missing_descriptor", mutated(lambda d: d["configuration"].pop("descriptor"))),
            ("empty_digest", mutated(lambda d: d["configuration"]["descriptor"].update({"digest": ""}))),
            ("non_str_digest", mutated(lambda d: d["configuration"]["descriptor"].update({"digest": 123}))),
            ("missing_name", mutated(lambda d: d["configuration"].pop("name"))),
            ("non_str_name", mutated(lambda d: d["configuration"].update({"name": [secret]}))),
            ("bad_creation_date", mutated(lambda d: d["configuration"].update({"creationDate": 42}))),
            ("bool_size", mutated(lambda d: d["configuration"]["descriptor"].update({"size": True}))),
            ("negative_size", mutated(lambda d: d["configuration"]["descriptor"].update({"size": -5}))),
            ("str_size", mutated(lambda d: d["configuration"]["descriptor"].update({"size": secret}))),
        )
        for label, payload in bad_common:
            self.update_fake_state(image_payload=payload)
            for cmd in (("images",), ("image", "inspect", "example/app:1.0")):
                with self.subTest(label=label, cmd=cmd):
                    res = self.docker(*cmd)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(res.stdout, "")
                    self.assertIn("expected Apple container 1.8.0", res.stderr)
                    self.assertNotIn(secret, res.stderr)

        bad_inspect_only = (
            ("missing_variants", mutated(lambda d: d.pop("variants"))),
            ("bad_variants_type", mutated(lambda d: d.update({"variants": secret}))),
            ("bad_variant_element", mutated(lambda d: d.update({"variants": [secret]}))),
            ("bad_platform_type", mutated(lambda d: d["variants"][0].update({"platform": secret}))),
            ("bad_platform_os", mutated(lambda d: d["variants"][0]["platform"].update({"os": 1}))),
            ("bool_variant_size", mutated(lambda d: d["variants"][0].update({"size": False}))),
            ("bad_variant_config", mutated(lambda d: d["variants"][0].update({"config": secret}))),
            ("bad_inner_config", mutated(lambda d: d["variants"][0]["config"].update({"config": secret}))),
            ("bad_entrypoint", mutated(lambda d: d["variants"][0]["config"]["config"].update({"Entrypoint": secret}))),
            ("bad_labels", mutated(lambda d: d["variants"][0]["config"]["config"].update({"Labels": [secret]}))),
            ("bad_rootfs", mutated(lambda d: d["variants"][0]["config"].update({"rootfs": secret}))),
            ("bad_diff_ids", mutated(lambda d: d["variants"][0]["config"]["rootfs"].update({"diff_ids": [123]}))),
        )
        for label, payload in bad_inspect_only:
            self.update_fake_state(image_payload=payload)
            with self.subTest(label=label):
                res = self.docker("image", "inspect", "example/app:1.0")
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")
                self.assertIn("expected Apple container 1.8.0", res.stderr)
                self.assertNotIn(secret, res.stderr)


if __name__ == "__main__":
    import unittest

    unittest.main()
