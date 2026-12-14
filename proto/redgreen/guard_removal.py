"""RED evidence by guard removal: drop one guard at a time and run the adapter suite.

Usage (from the openJiuwen checkout that holds jiuwen_memory_adapter/deerflow/):

    python proto/redgreen/guard_removal.py /path/to/agent-memory /path/to/python

Each mutation is a literal text replacement in manager.py. The original file is
restored after every run, also on failure. A mutation whose text is not found
is reported as such rather than skipped silently.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

MUTATIONS: list[tuple[str, str, str]] = [
    ("no marker neutralization", "content = neutralize_markers(content).strip()", "content = content.strip()"),
    ("no owner check", 'return owner == "*" or (user_id or "default") == owner', "return True"),
    ("tool-call AI messages kept", 'if kind in ("ai", "AIMessageChunk") and not _attempts_tool_call(message):', 'if kind in ("ai", "AIMessageChunk"):'),
    ("hidden human messages kept", 'if extra.get("hide_from_ui"):', "if False:"),
    ("no seen-turn cache", "return self._seen_key(thread_id, turn) in self._seen", "return False"),
    ("recall item isolation removed", "if not isinstance(content, str):\n                continue  # one malformed item costs only itself", "if content is None:\n                continue"),
    ("message isolation removed", "except Exception as exc:  # noqa: BLE001 - one unconvertible message costs only itself", "except ZeroDivisionError as exc:"),
    ("injection budget removed", "if used + cost > budget:", "if False:"),
    ("recall fails closed", 'except _Failure:\n            return ""  # already classified', 'except ZeroDivisionError:\n            return ""  # already classified'),
    ("timed-out capture re-offered", '"not_written", "timeout"})', '"not_written"})'),
    ("409 not final", "if status == 409:", "if status == -1:"),
    ("token not re-read after 401/403", "self._drop_connection()  # a reconnect may have reissued the token file", "pass"),
    ("timeout retried like a refusal", "if attempt == 0 and is_connection_refused(exc):", "if attempt == 0:"),
    ("no log dedup", "repeat = self._slot == signature", "repeat = False"),
    ("no re-arm on success", 'if self._slot is not None and self._slot[1] in ("*", endpoint):\n                self._slot = None', "if self._slot is not None:\n                pass"),
    ("service states owned per endpoint", 'signature = (failure, "*" if failure in _SERVICE_STATES else endpoint)', "signature = (failure, endpoint)"),
]


def run(repo: Path, python: str) -> int:
    target = repo / "jiuwen_memory_adapter" / "deerflow" / "manager.py"
    original = target.read_text(encoding="utf-8")
    print("| guard removed | tests failed | first failing tests |")
    print("|---|---|---|")
    try:
        for name, old, new in MUTATIONS:
            if original.count(old) != 1:
                print(f"| {name} | mutation text not found ({original.count(old)} matches) | |")
                continue
            target.write_text(original.replace(old, new), encoding="utf-8")
            result = subprocess.run(
                [python, "-m", "pytest", "tests/unit/jiuwen_memory_adapter/deerflow", "-q", "-p", "no:cacheprovider", "-o", "addopts="],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=900,
            )
            failed = sorted(set(re.findall(r"FAILED \S+::(\S+)", result.stdout)))
            summary = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.stderr[-200:]
            shown = ", ".join(failed[:3]) + (" ..." if len(failed) > 3 else "")
            print(f"| {name} | {summary} | {shown} |", flush=True)
    finally:
        target.write_text(original, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]), sys.argv[2]))
