from __future__ import annotations

import ast
import io
import sys
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDED_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "cache",
    "data",
    "assets",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
}
EXCLUDED_DIR_SUFFIXES = (".egg-info",)

PYTHON_SUFFIXES = {".py"}
TOML_SUFFIXES = {".toml"}
HTML_COMMENT_SUFFIXES = {".md", ".kml", ".xml"}
GITIGNORE_NAMES = {".gitignore"}

MAX_SNIPPET = 100
PYTHON_DOCSTRING_NODES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
BLOCK_COMMENT_OPEN = "/" + "*"


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(REPO_ROOT) if root == REPO_ROOT else path
        if any(part in EXCLUDED_DIR_NAMES for part in relative.parts):
            continue
        if any(part.endswith(EXCLUDED_DIR_SUFFIXES) for part in relative.parts):
            continue
        if path.suffix in PYTHON_SUFFIXES | TOML_SUFFIXES | HTML_COMMENT_SUFFIXES or path.name in GITIGNORE_NAMES:
            yield path


def check_python(path: Path):
    violations = []
    source = path.read_text(encoding="utf-8")
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError) as error:
        return [(getattr(error, "lineno", 1), "tokenize-error", str(error))]
    fstring_middle = getattr(tokenize, "FSTRING_MIDDLE", None)
    for token in tokens:
        if token.type == tokenize.COMMENT:
            violations.append((token.start[0], "comment", token.string))
        elif token.type == tokenize.STRING or token.type == fstring_middle:
            for offset, line in enumerate(token.string.splitlines()):
                stripped = line.lstrip()
                if stripped.startswith("//") or BLOCK_COMMENT_OPEN in stripped:
                    violations.append((token.start[0] + offset, "string-comment", stripped))
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        violations.append((error.lineno or 1, "parse-error", str(error)))
        return violations
    for node in ast.walk(tree):
        if isinstance(node, PYTHON_DOCSTRING_NODES) and ast.get_docstring(node) is not None:
            violations.append((getattr(node, "lineno", 1), "docstring", "docstring"))
    return violations


def check_toml(path: Path):
    violations = []
    multiline = None
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        index = 0
        while index < len(line):
            char = line[index]
            if multiline is not None:
                if line.startswith(multiline, index):
                    multiline = None
                    index += len(multiline)
                else:
                    index += 1
                continue
            if line.startswith(('"""', "'''"), index):
                multiline = line[index : index + 3]
                index += 3
                continue
            if char in "\"'":
                quote = char
                index += 1
                while index < len(line):
                    if line[index] == "\\" and quote == '"':
                        index += 2
                        continue
                    if line[index] == quote:
                        index += 1
                        break
                    index += 1
                continue
            if char == "#":
                violations.append((lineno, "toml-comment", line.strip()))
                break
            index += 1
    return violations


def check_gitignore(path: Path):
    violations = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.startswith("#"):
            violations.append((lineno, "gitignore-comment", line.strip()))
    return violations


def check_html_comment(path: Path):
    violations = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        index = line.find("<!--")
        if index != -1:
            violations.append((lineno, "html-comment", line.strip()))
    return violations


CHECKERS = {
    ".py": check_python,
    ".toml": check_toml,
    ".gitignore": check_gitignore,
}
CHECKERS.update({suffix: check_html_comment for suffix in HTML_COMMENT_SUFFIXES})


def check_file(path: Path):
    checker = CHECKERS.get(path.name) or CHECKERS.get(path.suffix)
    if checker is None:
        return []
    return checker(path)


def main(argv: list[str]) -> int:
    targets = [Path(argument) for argument in argv[1:]] or [REPO_ROOT]
    violations = []
    for target in targets:
        for path in iter_files(target):
            for lineno, kind, snippet in check_file(path):
                snippet = snippet[:MAX_SNIPPET]
                violations.append(f"{path}:{lineno}: {kind}: {snippet}")
    if violations:
        print(f"{len(violations)} violation(s) of the comment ban:", file=sys.stderr)
        for line in violations:
            print(line, file=sys.stderr)
        print(
            "Comments and docstrings are banned in this repository; make the code "
            "self-documenting and put rationale in the PR description, issues, or "
            "docs/CODING_STANDARDS.md. See docs/CODING_STANDARDS.md for the full rule.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
