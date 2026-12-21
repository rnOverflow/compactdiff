#!/usr/bin/env python3
"""compactdiff: see what Claude Code's compaction dropped from a session.

Reads the log Claude Code already keeps. For each compaction it takes what you did before it (files
changed, what you asked for, what failed) and checks whether the summary that replaced it mentions
those things. What it flags is a likely loss, not proof: the check is by words, not by meaning.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

PROJECTS = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects"
CHANGES = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
RULE = re.compile(r"\b(never|always|don'?t|do not|must|only|make sure|from now on|remember|avoid)\b", re.I)
WORDS = re.compile(r"[a-z0-9_]{5,}")
LOST_BELOW = 0.4      # share of a prompt's longer words that the summary must contain
MIN_WORDS = 3         # shorter prompts ("yes", "go on") carry nothing to check
SHOWN = 10


def plain(text) -> str:
    return "".join(c if c.isprintable() else " " for c in str(text))


def mask(text: str) -> str:
    text = re.sub(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b(\s*[=:]\s*)\S+", r"\1\2[masked]", text)
    return re.sub(r"[A-Za-z0-9_\-]{24,}", "[masked]", text)


def text_of(content) -> str:
    """All the text in a message: strings, text blocks, tool inputs and tool results."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            parts.append(json.dumps(block.get("input"), ensure_ascii=False))
        inner = block.get("text") if block.get("text") is not None else block.get("content")
        parts.append(text_of(inner) if isinstance(inner, (list, str)) else "")
    return "\n".join(p for p in parts if p)


def read_rows(path: Path) -> list:
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def words(text: str) -> set:
    return set(WORDS.findall(text.lower()))


def covered(text: str, context_words: set) -> bool:
    mine = words(text)
    if not mine:
        return True
    return len(mine & context_words) / len(mine) >= LOST_BELOW


def typed(row: dict) -> str:
    if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary") or row.get("isSidechain"):
        return ""
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return ""
    text = re.sub(r"\A(?:\s*<system-reminder>.*?</system-reminder>)+", "", text_of(content), flags=re.S).strip()
    return "" if not text or text.startswith("<") or text.startswith("[Request interrupted") else text


def short(text: str, size: int = 160) -> str:
    return " ".join(plain(text).split())[:size]


def message_of(row: dict) -> dict:
    return row["message"] if isinstance(row.get("message"), dict) else {}


def analyse(path: Path) -> list:
    rows = read_rows(path)
    where = {r.get("uuid"): i for i, r in enumerate(rows) if r.get("uuid")}
    found, window_start = [], 0
    for i, row in enumerate(rows):
        if not (row.get("type") == "system" and row.get("subtype") == "compact_boundary"):
            continue
        meta = row.get("compactMetadata") if isinstance(row.get("compactMetadata"), dict) else {}
        summary_at = next((j for j in range(i + 1, min(i + 30, len(rows)))
                           if rows[j].get("isCompactSummary") and rows[j].get("type") == "user"), None)
        summary = text_of(message_of(rows[summary_at]).get("content")) if summary_at is not None else ""
        segment = meta.get("preservedSegment") if isinstance(meta.get("preservedSegment"), dict) else {}
        head, tail = where.get(segment.get("headUuid")), where.get(segment.get("tailUuid"))
        if head is None or tail is None or not window_start <= head <= tail <= i:
            head, tail = i, i - 1
        kept = "\n".join(text_of(message_of(r).get("content")) for r in rows[head:tail + 1])
        context = (summary + "\n" + kept).lower()
        context_words = words(context)

        calls, changed, instructions, requests, failures = {}, [], [], [], []
        for row in rows[window_start:head]:
            if row.get("isSidechain"):
                continue
            content = message_of(row).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                    calls[block.get("id")] = (str(block.get("name")), block["input"])
                    field = CHANGES.get(block.get("name"))
                    target = block["input"].get(field) if field else None
                    if isinstance(target, str) and target not in changed:
                        changed.append(target)
                elif block.get("type") == "tool_result" and block.get("is_error"):
                    name, args = calls.get(block.get("tool_use_id"), ("tool", {}))
                    what = args.get("command") or args.get("file_path") or args.get("pattern") or ""
                    error = [l for l in text_of(block.get("content")).splitlines() if l.strip() and not l.startswith("Exit code")]
                    failures.append(f"{name} {short(str(what), 70)} -> {short(error[0] if error else 'failed', 90)}")
            prompt = typed(row)
            if prompt and len(words(prompt)) >= MIN_WORDS and not covered(prompt, context_words):
                (instructions if RULE.search(prompt) else requests).append(short(prompt, 300))

        def named(file):
            base = file.replace("\\", "/").rsplit("/", 1)[-1].lower()
            return file.lower() in context or (len(base) >= 3 and base in context)

        found.append({
            "at": row.get("timestamp"), "trigger": str(meta.get("trigger") or "?"),
            "pre": meta.get("preTokens"), "post": meta.get("postTokens"), "summary_chars": len(summary),
            "files_changed": len(changed), "files_lost": [f for f in changed if not named(f)],
            "instructions_lost": instructions, "requests_lost": requests,
            "failures_lost": [f for f in failures if not covered(f, context_words)],
        })
        window_start = (summary_at + 1) if summary_at is not None else i + 1
    return found


def sessions(root=None) -> list:
    root = PROJECTS if root is None else root
    found = [p for p in root.glob("*/*.jsonl") if p.is_file() and not p.is_symlink()]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def find(wanted, cwd, root=None) -> Path:
    found = sessions(root)
    if wanted:
        matches = [p for p in found if p.stem.startswith(wanted)]
        if len(matches) > 1:
            raise SystemExit(f"'{plain(wanted)}' matches {len(matches)} sessions; give more of the id")
        if not matches:
            raise SystemExit(f"no session starts with '{plain(wanted)}'; see: compactdiff list")
        return matches[0]
    for folder in (Path(cwd), *Path(cwd).parents):
        here = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
        nearby = [p for p in found if p.parent.name == here]
        if nearby:
            return nearby[0]
    raise SystemExit("no session for this folder; see: compactdiff list")


def num(value) -> str:
    return f"{value:,}" if isinstance(value, int) else "?"


def lines_of(items, indent="    ") -> list:
    out = [f"{indent}- {plain(i)}" for i in items[:SHOWN]]
    return out + ([f"{indent}... and {len(items) - SHOWN} more"] if len(items) > SHOWN else [])


def report(name: str, number: int, total: int, c: dict) -> str:
    drop = ""
    if isinstance(c["pre"], int) and isinstance(c["post"], int) and c["pre"]:
        drop = f" ({100 * (c['pre'] - c['post']) // c['pre']}% dropped)"
    out = [f"{name}: compaction {number} of {total} ({plain(c['trigger'])})",
           f"  context {num(c['pre'])} -> {num(c['post'])} tokens{drop}; the summary is {num(c['summary_chars'])} characters",
           f"  files changed before it: {c['files_changed']}, not named in the summary: {len(c['files_lost'])}"]
    for title, items in (("files changed but not named", c["files_lost"]),
                         ("your instructions the summary does not seem to carry", c["instructions_lost"]),
                         ("your requests the summary does not seem to carry", c["requests_lost"]),
                         ("failed attempts it does not mention", c["failures_lost"])):
        if items:
            out += [f"  {title}:"] + lines_of(items)
    if not any((c["files_lost"], c["instructions_lost"], c["requests_lost"], c["failures_lost"])):
        out.append("  nothing obviously missing")
    out.append("  (a word-level check: a flagged item may still be summarised in other words)")
    return "\n".join(out)


def restore_note(c: dict) -> str:
    parts = ["Context was compacted. These details from before may have been dropped from the summary:"]
    for title, items in (("Instructions I gave earlier", c["instructions_lost"]), ("Things I asked for earlier", c["requests_lost"]),
                         ("Files changed earlier that the summary does not name", c["files_lost"]),
                         ("Attempts that failed earlier", c["failures_lost"])):
        if items:
            parts += ["", f"{title}:"] + [mask(f"- {plain(i)}") for i in items[:SHOWN]]
    return "\n".join(parts) if len(parts) > 1 else "Nothing obviously missing from the summary."


def main(argv=None):
    parser = argparse.ArgumentParser(prog="compactdiff", description="See what a compaction dropped.")
    parser.add_argument("session", nargs="?", help="'list', 'current', or the start of a session id; default: this folder's newest")
    parser.add_argument("--which", type=int, help="which compaction, counted from 1 (default: the last)")
    parser.add_argument("--restore", action="store_true", help="print a note to paste back into the session")
    args = parser.parse_args(argv)

    if args.session == "list":
        shown = 0
        for path in sessions():
            try:
                if '"compact_boundary"' not in path.read_text(encoding="utf-8", errors="replace"):
                    continue
            except OSError:
                continue
            count = len(analyse(path))
            if count:
                when = datetime.fromtimestamp(path.stat().st_mtime).strftime("%d %b %H:%M")
                print(plain(f"{path.stem[:8]}  {when}  {count} compaction(s)  {path.parent.name[-30:]}"))
                shown += 1
            if shown >= 20:
                break
        if not shown:
            print("no session has been compacted")
        return 0

    wanted = os.environ.get("CLAUDE_CODE_SESSION_ID") if args.session == "current" else args.session
    path = find(wanted, os.getcwd())
    found = analyse(path)
    if not found:
        print(f"no compaction in session {plain(path.stem[:8])}")
        return 0
    which = len(found) if args.which is None else args.which
    if not 1 <= which <= len(found):
        raise SystemExit(f"this session has {len(found)} compaction(s); --which takes 1 to {len(found)}")
    chosen = found[which - 1]
    print(restore_note(chosen) if args.restore else report(plain(path.stem[:8]), which, len(found), chosen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
