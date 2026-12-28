from __future__ import annotations

import json
import re
import subprocess

_TIMEOUT = 30


class SearchUnavailable(RuntimeError):
    """ripgrep could not run; the caller must not report this as "no matches"."""


def search(root, query: str, regex: bool, word: bool, case: bool, exclusions: list[str]) -> list[dict]:
    """Project-wide ripgrep search, grouped by file."""
    if not query:
        return []
    results: list[dict] = []
    by_file: dict[str, int] = {}
    total = 0
    for raw in _run_ripgrep(root, query, regex, word, case, exclusions).split("\n"):
        if total >= 2000 or not raw:
            break
        if _consume_match(raw, results, by_file):
            total += 1
    return results


def _run_ripgrep(root, query: str, regex: bool, word: bool, case: bool, exclusions: list[str]) -> str:
    """Raw --json stdout, or SearchUnavailable if ripgrep could not do the search."""
    args = ["--json", "--max-count", "500", "--max-columns", "500", "--max-filesize", "2M"]
    for glob in exclusions:
        args += ["--glob", glob]
    if not regex:
        args.append("--fixed-strings")
    if word:
        args.append("--word-regexp")
    args.append("--case-sensitive" if case else "--ignore-case")
    args += ["--", query]

    try:
        proc = subprocess.run(
            ["rg", *args], cwd=root, text=True, capture_output=True, timeout=_TIMEOUT
        )
    except FileNotFoundError as error:
        raise SearchUnavailable("ripgrep (rg) is not installed on this server.") from error
    except subprocess.TimeoutExpired as error:
        raise SearchUnavailable(f"Search timed out after {_TIMEOUT}s. Try a narrower query.") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise SearchUnavailable(f"Search could not run: {error}") from error
    # rg exits 1 on "no matches" and 2 on a bad pattern or unreadable tree.
    if proc.returncode > 1:
        raise SearchUnavailable(proc.stderr.strip().split("\n")[-1] or "Search failed.")
    return proc.stdout


def _consume_match(raw: str, results: list[dict], by_file: dict[str, int]) -> bool:
    """Add one ripgrep match; return False when the limit is reached."""
    try:
        event = json.loads(raw)
    except ValueError:
        return False
    if event.get("type") != "match":
        return False
    data = event["data"]
    path = data["path"]["text"]
    if path not in by_file:
        results.append({"file": path, "matches": []})
        by_file[path] = len(results) - 1
    submatches = data.get("submatches") or [{}]
    results[by_file[path]]["matches"].append(
        {
            "line": data["line_number"],
            "text": data["lines"]["text"],
            "start": submatches[0].get("start", 0),
            "end": submatches[0].get("end", 0),
        }
    )
    return True


def replace(workspace, query: str, replacement: str, regex: bool, case: bool, word: bool, files: list[str]) -> int:
    """Replace across the given files with ripgrep; returns the count of files changed."""
    args = ["rg", "--no-config", "--passthru", "--text", "--encoding=none", "--color=never"]
    args += ["--no-filename", "--no-line-number", "--case-sensitive" if case else "--ignore-case"]
    if not regex:
        args.append("--fixed-strings")
    if word:
        args.append("--word-regexp")
    args += [f"--replace={_replacement_template(replacement, regex)}", f"--regexp={query}", "-"]

    changed = 0
    for name in files:
        target = workspace.safe(name)
        try:
            source = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        output = _run_replace(args, source)
        if output != source:
            target.write_bytes(output.encode("utf-8"))
            changed += 1
    return changed


def _run_replace(args: list[str], source: str) -> str:
    """The text with every match replaced, or SearchUnavailable if ripgrep could not do it."""
    try:
        proc = subprocess.run(args, input=source.encode("utf-8"), capture_output=True, timeout=_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SearchUnavailable(f"Replace could not run: {error}") from error
    # rg exits 1 when nothing matched.
    if proc.returncode == 1:
        return source
    if proc.returncode:
        raise SearchUnavailable(proc.stderr.decode(errors="replace").strip().split("\n")[-1] or "Replace failed.")
    output = proc.stdout.decode("utf-8")
    # rg ends its last line with a newline even when the source does not.
    return output if source.endswith("\n") else output.removesuffix("\n")


def _replacement_template(replacement: str, regex: bool) -> str:
    """The replacement in ripgrep syntax. A regex replacement uses `&` for the match and `\\1` for a group."""
    if not regex:
        return replacement.replace("$", "$$")

    def translate(token: re.Match) -> str:
        text = token.group()
        if text == "&":
            return "${0}"
        if text[0] == "\\" and text[1].isdigit():
            return f"${{{text[1]}}}"
        return {"$": "$$", "\\n": "\n", "\\t": "\t"}.get(text, text[-1].replace("$", "$$"))

    return re.sub(r"\\[\s\S]|[&$]", translate, replacement)
