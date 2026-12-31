#!/usr/bin/env python3
"""Offline structural checks for a published Blazor WebAssembly directory."""

from __future__ import annotations

import argparse
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


class ValidationError(Exception):
    """The publish tree or its manifest does not meet the local contract."""


class StrictHTML(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.references: list[str] = []
        self.bases: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "base" and values.get("href") is not None:
            self.bases.append(values["href"] or "")
        if tag in {"script", "link"}:
            field = "src" if tag == "script" else "href"
            if values.get(field):
                self.references.append(values[field] or "")
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        return

    def handle_endtag(self, tag: str) -> None:
        if tag in self.VOID:
            self.errors.append(f"void tag closed: {tag}")
        elif not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unexpected closing tag: {tag}")
        else:
            self.stack.pop()

    def unknown_decl(self, data: str) -> None:
        self.errors.append(f"unsupported declaration: {data}")


def _safe_relative_path(reference: str) -> PurePosixPath:
    parsed = urlsplit(reference)
    if parsed.scheme or parsed.netloc or not reference or reference.startswith(("/", "\\")):
        raise ValidationError(f"unsafe or non-relative reference: {reference!r}")
    path = parsed.path
    if "\\" in path:
        raise ValidationError(f"backslash in reference: {reference!r}")
    parts = PurePosixPath(path).parts
    if not parts or any(part in {"..", "."} for part in parts):
        raise ValidationError(f"traversal or empty reference: {reference!r}")
    return PurePosixPath(*parts)


def validate(publish_dir: Path) -> None:
    root = publish_dir.resolve()
    index_path = root / "index.html"
    if not index_path.is_file():
        raise ValidationError("publish root index.html is missing")
    try:
        source = index_path.read_text(encoding="utf-8")
        parser = StrictHTML()
        parser.feed(source)
        parser.close()
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValidationError("index.html is unreadable or invalid UTF-8") from exc
    if parser.errors or parser.stack:
        raise ValidationError("index.html has malformed tag structure")
    if parser.bases != ["./"]:
        raise ValidationError("index.html must contain exactly one base href='./'")

    resolved_references: list[Path] = []
    for reference in parser.references:
        relative = _safe_relative_path(reference)
        target = (root / Path(*relative.parts)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValidationError(f"referenced file is missing or outside publish root: {reference}")
        resolved_references.append(target)

    for required in ("app.css", "triangle.js", "_framework/blazor.webassembly.js"):
        target = root / required
        if not target.is_file() or target.stat().st_size == 0:
            raise ValidationError(f"required published file is missing or empty: {required}")
    if not any(path.name == "blazor.webassembly.js" for path in resolved_references):
        raise ValidationError("index.html does not reference the Blazor runtime JavaScript")
    wasm_files = list((root / "_framework").rglob("*.wasm")) if (root / "_framework").is_dir() else []
    if not wasm_files or any(not path.is_file() or path.stat().st_size == 0 for path in wasm_files):
        raise ValidationError("published Blazor runtime has no non-empty WebAssembly file")


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("publish_dir", type=Path)
    args = cli.parse_args()
    try:
        validate(args.publish_dir)
    except ValidationError as exc:
        cli.exit(1, f"validation failed: {exc}\n")
    print("Blazor publish structure is valid (rendering not measured).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
