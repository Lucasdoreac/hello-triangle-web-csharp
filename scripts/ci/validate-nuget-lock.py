#!/usr/bin/env python3
"""Validate the public NuGet packages.lock.json shape without exposing content."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any


MAX_LOCK_BYTES = 64 * 1024
_NAME = re.compile(r"^[A-Za-z0-9_.+\-]+$")
_VERSION = re.compile(r"^[A-Za-z0-9_.+*<>=(), \-\[\]]+$")
_TFM = re.compile(r"^(?:net(?:standard|coreapp)?[0-9]+(?:\.[0-9]+){0,2})$")
_RID = re.compile(r"^(?:linux|win|osx|freebsd|android|ios|browser|maccatalyst|tizen)(?:-[a-z0-9]+)*$")
_PACKAGE_FIELDS = {"type", "requested", "resolved", "contentHash", "dependencies"}


class LockValidationError(ValueError):
    """The lock file is oversized, unsafe, ambiguous, or outside the NuGet schema."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LockValidationError("lock JSON contains a duplicate key")
        result[key] = value
    return result


def validate_lock(raw: bytes) -> tuple[str, list[str]]:
    if not raw or len(raw) > MAX_LOCK_BYTES:
        raise LockValidationError("lock file is empty or exceeds 64 KiB")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, LockValidationError):
        raise LockValidationError("lock file is not valid unambiguous JSON") from None

    if not isinstance(data, dict) or set(data) != {"version", "dependencies"}:
        raise LockValidationError("lock file is outside the supported NuGet schema")
    if type(data["version"]) is not int or data["version"] != 1:
        raise LockValidationError("lock file is outside the supported NuGet schema")
    frameworks = data["dependencies"]
    if not isinstance(frameworks, dict) or not frameworks:
        raise LockValidationError("lock file is outside the supported NuGet schema")

    package_hashes: list[str] = []
    for framework, packages in frameworks.items():
        if not isinstance(framework, str) or not isinstance(packages, dict):
            raise LockValidationError("lock file contains an unsafe framework entry")
        parts = framework.split("/")
        if len(parts) > 2 or not _TFM.fullmatch(parts[0]) or (len(parts) == 2 and not _RID.fullmatch(parts[1])):
            raise LockValidationError("lock file contains an unsafe TFM or RID")
        for name, package in packages.items():
            if not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(package, dict):
                raise LockValidationError("lock file contains an unsafe package entry")
            kind = package.get("type")
            if not isinstance(kind, str) or kind not in {"Direct", "Transitive"} or set(package) - _PACKAGE_FIELDS:
                raise LockValidationError("lock file contains fields outside the supported NuGet schema")
            required = {"type", "resolved", "contentHash"} | ({"requested"} if kind == "Direct" else set())
            if not required.issubset(package):
                raise LockValidationError("lock file is missing a required package field")
            for field in ("requested", "resolved"):
                if field in package and (
                    not isinstance(package[field], str) or not _VERSION.fullmatch(package[field])
                ):
                    raise LockValidationError("lock file contains an unsafe version value")
            content_hash = package["contentHash"]
            if not isinstance(content_hash, str):
                raise LockValidationError("lock file contains an invalid package hash")
            try:
                decoded_hash = base64.b64decode(content_hash, validate=True)
            except (ValueError, base64.binascii.Error):
                raise LockValidationError("lock file contains an invalid package hash") from None
            if len(decoded_hash) != 64:
                raise LockValidationError("lock file contains an invalid package hash")
            package_hashes.append(content_hash)
            dependencies = package.get("dependencies", {})
            if not isinstance(dependencies, dict):
                raise LockValidationError("lock file contains an invalid dependency map")
            for dependency_name, version in dependencies.items():
                if not isinstance(dependency_name, str) or not _NAME.fullmatch(dependency_name):
                    raise LockValidationError("lock file contains an unsafe dependency name")
                if not isinstance(version, str) or not _VERSION.fullmatch(version):
                    raise LockValidationError("lock file contains an unsafe dependency version")

    return hashlib.sha256(raw).hexdigest(), package_hashes


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("lock_file", type=Path)
    cli.add_argument("--emit-base64", action="store_true")
    args = cli.parse_args()
    try:
        raw = args.lock_file.read_bytes()
    except OSError:
        cli.exit(1, "lock validation failed: file is unavailable\n")
    try:
        digest, package_hashes = validate_lock(raw)
    except LockValidationError as exc:
        cli.exit(1, f"lock validation failed: {exc}\n")
    print(f"lock-sha256:{digest}")
    if args.emit_base64:
        print("NUGET_LOCK_BASE64_BEGIN")
        import sys
        sys.stdout.write(base64.b64encode(raw).decode("ascii") + "\n")
        print("NUGET_LOCK_BASE64_END")
    for package_hash in package_hashes:
        print(f"package-content-hash:{package_hash}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
