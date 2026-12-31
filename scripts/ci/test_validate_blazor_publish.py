from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


def _load(name: str, filename: str):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_publish = _load("validate_blazor_publish", "validate-blazor-publish.py")
_lock = _load("validate_nuget_lock", "validate-nuget-lock.py")


class WorkflowSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
        cls.source = workflow.read_text(encoding="utf-8")
        lines = cls.source.splitlines()
        cls.run_blocks: list[str] = []
        for index, line in enumerate(lines):
            match = re.match(r"^(\s*)run:\s*(\|)?\s*(.*)$", line)
            if not match:
                continue
            indent = len(match.group(1))
            if match.group(2):
                body = []
                for body_line in lines[index + 1:]:
                    if body_line.strip() and len(body_line) - len(body_line.lstrip()) <= indent:
                        break
                    body.append(body_line)
                cls.run_blocks.append("\n".join(body))
            else:
                cls.run_blocks.append(match.group(3))

    def test_run_blocks_have_no_github_expression_interpolation(self) -> None:
        for block in self.run_blocks:
            self.assertNotRegex(block, r"\$\{\{\s*github\.")

    def test_bootstrap_guard_uses_quoted_native_environment_variables(self) -> None:
        matching = [line.strip() for block in self.run_blocks for line in block.splitlines()
                    if 'if [ "$GITHUB_EVENT_NAME"' in line]
        self.assertEqual(len(matching), 1)
        self.assertIn('[ "$GITHUB_REF" != "refs/heads/bootstrap-nuget-lock" ]', matching[0])

    def test_synthetic_refs_outside_scope_remain_data(self) -> None:
        guard = next(line.strip()[3:].removesuffix("; then") for block in self.run_blocks
                     for line in block.splitlines() if 'if [ "$GITHUB_EVENT_NAME"' in line)
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "should-not-exist"
            for synthetic_ref in (
                "refs/heads/other; touch " + str(marker),
                "$(touch " + str(marker) + ")",
            ):
                with self.subTest(ref=synthetic_ref):
                    env = os.environ | {
                        "GITHUB_EVENT_NAME": "push",
                        "GITHUB_REF": synthetic_ref,
                    }
                    result = subprocess.run(
                        ["bash", "-c", f"if {guard}; then exit 19; else exit 0; fi"],
                        env=env,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 19)
                    self.assertFalse(marker.exists())

    def test_bootstrap_scope_allows_pull_request_and_named_branch(self) -> None:
        guard = next(line.strip()[3:].removesuffix("; then") for block in self.run_blocks
                     for line in block.splitlines() if 'if [ "$GITHUB_EVENT_NAME"' in line)
        for event, ref in (("pull_request", "refs/pull/7/merge"),
                           ("push", "refs/heads/bootstrap-nuget-lock")):
            with self.subTest(event=event, ref=ref):
                result = subprocess.run(
                    ["bash", "-c", f"if {guard}; then exit 19; else exit 0; fi"],
                    env=os.environ | {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref},
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0)


class PublishValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.publish = self.root / "publish" / "wwwroot"
        self.publish.mkdir(parents=True)
        (self.publish / "_framework").mkdir()
        self._write_publish()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_publish(self, *, index: str | None = None) -> None:
        files = {
            "index.html": index or '<!doctype html><html><head><base href="./"><link rel="stylesheet" href="app.css"></head><body><script src="_framework/blazor.webassembly.js"></script></body></html>',
            "app.css": "body{}",
            "triangle.js": "export function draw() {}",
            "_framework/blazor.webassembly.js": "// runtime fixture",
            "_framework/dotnet.native.wasm": "wasm-fixture",
        }
        for name, content in files.items():
            path = self.publish / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def test_accepts_valid_publish_wwwroot_without_internal_manifest(self) -> None:
        _publish.validate(self.publish)

    def test_rejects_missing_index(self) -> None:
        (self.publish / "index.html").unlink()
        with self.assertRaisesRegex(_publish.ValidationError, "index.html is missing"):
            _publish.validate(self.publish)

    def test_rejects_missing_css(self) -> None:
        (self.publish / "app.css").unlink()
        with self.assertRaisesRegex(_publish.ValidationError, "app.css"):
            _publish.validate(self.publish)

    def test_rejects_missing_triangle_module(self) -> None:
        (self.publish / "triangle.js").unlink()
        with self.assertRaisesRegex(_publish.ValidationError, "triangle.js"):
            _publish.validate(self.publish)

    def test_rejects_missing_runtime_javascript(self) -> None:
        (self.publish / "_framework/blazor.webassembly.js").unlink()
        with self.assertRaisesRegex(_publish.ValidationError, "blazor.webassembly.js"):
            _publish.validate(self.publish)

    def test_rejects_missing_runtime_wasm(self) -> None:
        (self.publish / "_framework/dotnet.native.wasm").unlink()
        with self.assertRaisesRegex(_publish.ValidationError, "no non-empty WebAssembly"):
            _publish.validate(self.publish)

    def test_rejects_empty_required_file(self) -> None:
        (self.publish / "triangle.js").write_bytes(b"")
        with self.assertRaisesRegex(_publish.ValidationError, "triangle.js"):
            _publish.validate(self.publish)

    def test_rejects_parent_traversal_reference(self) -> None:
        self._write_publish(index='<html><head><base href="./"><script src="../outside.js"></script></head><body></body></html>')
        with self.assertRaisesRegex(_publish.ValidationError, "traversal"):
            _publish.validate(self.publish)

    def test_rejects_wrong_base_and_malformed_html(self) -> None:
        self._write_publish(index='<html><head><base href="/"></head><body></html>')
        with self.assertRaises(_publish.ValidationError):
            _publish.validate(self.publish)


class NuGetLockValidatorTests(unittest.TestCase):
    @staticmethod
    def _lock_object() -> dict:
        content_hash = base64.b64encode(b"p" * 64).decode("ascii")
        return {
            "version": 1,
            "dependencies": {
                "net10.0": {
                    "Example.Direct": {
                        "type": "Direct",
                        "requested": "[10.0.0, )",
                        "resolved": "10.0.0",
                        "contentHash": content_hash,
                        "dependencies": {"Example.Transitive": "[2.0.0, )"},
                    },
                    "Example.Transitive": {
                        "type": "Transitive",
                        "resolved": "2.0.0",
                        "contentHash": content_hash,
                    },
                }
            },
        }

    def test_accepts_direct_and_transitive_without_transitive_requested(self) -> None:
        raw = json.dumps(self._lock_object()).encode("utf-8")
        digest, package_hashes = _lock.validate_lock(raw)
        self.assertEqual(len(digest), 64)
        self.assertEqual(len(package_hashes), 2)

    def test_accepts_strict_tfm_with_rid(self) -> None:
        data = self._lock_object()
        data["dependencies"]["net10.0/linux-x64"] = data["dependencies"].pop("net10.0")
        _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_unsafe_tfm_and_rid(self) -> None:
        for key in ("../net10.0", "net10.0/https://host", "net10.0/../../escape"):
            with self.subTest(key=key):
                data = self._lock_object()
                data["dependencies"][key] = data["dependencies"].pop("net10.0")
                with self.assertRaises(_lock.LockValidationError):
                    _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_direct_without_requested(self) -> None:
        data = self._lock_object()
        del data["dependencies"]["net10.0"]["Example.Direct"]["requested"]
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_missing_direct_content_hash(self) -> None:
        data = self._lock_object()
        del data["dependencies"]["net10.0"]["Example.Direct"]["contentHash"]
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_missing_transitive_content_hash(self) -> None:
        data = self._lock_object()
        del data["dependencies"]["net10.0"]["Example.Transitive"]["contentHash"]
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_non_string_package_type(self) -> None:
        data = self._lock_object()
        data["dependencies"]["net10.0"]["Example.Direct"]["type"] = []
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_url(self) -> None:
        data = self._lock_object()
        data["dependencies"]["net10.0"]["Example.Direct"]["resolved"] = "https://packages.example/10.0.0"
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_credentials(self) -> None:
        data = self._lock_object()
        data["dependencies"]["net10.0"]["Example.Direct"]["requested"] = "user:secret@example"
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(json.dumps(data).encode("utf-8"))

    def test_rejects_duplicate_json_key(self) -> None:
        raw = b'{"version":1,"version":1,"dependencies":{"net10.0":{}}}'
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(raw)

    def test_rejects_size_above_limit(self) -> None:
        with self.assertRaises(_lock.LockValidationError):
            _lock.validate_lock(b" " * (64 * 1024 + 1))


if __name__ == "__main__":
    unittest.main()
