"""The gold standard: every later version of christel must pass this.

    python tests/gold.py            runs everything that needs neither Claude nor David, and compares with the lock
    python tests/gold.py --lock VERSION   the same; if all is right, writes the lock (tests/GOLD.json)

It runs all unit tests with 150 random sequences, the 25 steps, the 27 scenarios, the batch run, and David's 14 tests with
a simulated David. It is offline and sends nothing. The lock holds a checksum of every test, made-up letter, instruction,
sub-agent, prompt, tool description and model name. A new test may be added at any time; a locked one that was changed or
removed is reported, because a new version must not pass by lowering the bar. Only David decides to lock again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "tests/GOLD.json"
TEXT = {".py", ".json", ".md", ".txt", ".toml"}
PARTS, SEQUENCES = 12, "150"
MODELS = """
import asyncio, json
from christel import config, extraction, mcp_server
tools = asyncio.run(mcp_server.server.list_tools())
print(json.dumps({"weak model": config.weak_model(), "strong model": config.strong_model(), "prompt": extraction.SYSTEM_PROMPT,
    "server instructions": mcp_server.server.instructions} | {f"tool {tool.name}": [tool.description, tool.input_schema] for tool in tools}))
"""


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def current() -> dict[str, str]:
    """Name: checksum, of everything that is locked."""
    files = [path for path in (ROOT / "tests").rglob("*") if path.is_file() and "__pycache__" not in path.parts and path != LOCK]
    files += [ROOT / "CLAUDE_APP_SETUP.md", ROOT / "TESTING.md", ROOT / "docs/acceptance_test.md", *(ROOT / ".claude/agents").glob("*.md")]
    found = {}
    for path in files:
        content = path.read_bytes()  # git may change the line ends of a text
        found[path.relative_to(ROOT).as_posix()] = digest(content.replace(b"\r\n", b"\n") if path.suffix in TEXT else content)
    clean = {name: value for name, value in os.environ.items() if not name.startswith("CHRISTEL_")}
    shown = subprocess.run([sys.executable, "-c", MODELS], env=clean | {"PYTHON_DOTENV_DISABLED": "1"}, capture_output=True, text=True)
    if shown.returncode:
        sys.exit(f"The prompts and tools cannot be read:\n{shown.stderr[-2000:]}")
    for name, value in json.loads(shown.stdout).items():
        found[name] = value if name.endswith("model") else digest(json.dumps(value, sort_keys=True).encode())
    return dict(sorted(found.items()))


def run_all(folder: Path) -> list[str]:
    """Everything side by side. Returns what failed."""
    env = os.environ | {"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "CHRISTEL_RANDOM_SEQUENCES": SEQUENCES}
    test = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    listed = subprocess.run([*test, "--collect-only", "tests"], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    names = [line for line in listed.stdout.splitlines() if "::" in line]
    if listed.returncode or not names:
        return [f"the tests cannot be collected:\n{listed.stdout[-2000:]}"]
    live, sitting = "tests/acceptance/live_run.py", "tests/acceptance/sitting.py"
    jobs = {
        "the 25 steps": [sys.executable, live, str(folder / "a"), "part1", "--fake", "--to", "20"],
        "the batch run": [sys.executable, live, str(folder / "c"), "part3", "--fake"],
        "David's 14 tests": [sys.executable, sitting, "play", str(folder / "d")],
    }
    for number in range(3):
        jobs[f"the 27 scenarios, part {number + 1}"] = [
            sys.executable, live, str(folder / f"b{number}"), "part2", *map(str, range(1 + number, 28, 3)), "--fake"]
    for number in range(PARTS):
        chosen = folder / f"tests_{number}.txt"
        chosen.write_text("\n".join(names[number::PARTS]), encoding="utf-8")
        jobs[f"unit tests, part {number + 1}"] = [*test, "--tb=short", f"--basetemp={folder / f't{number}'}", f"@{chosen}"]
    running = {}
    for name, command in jobs.items():
        out = open(folder / f"{len(running)}.log", "w", encoding="utf-8")  # noqa: SIM115
        running[name] = subprocess.Popen(command, cwd=ROOT, env=env, stdout=out, stderr=out), out
    failed, begun, seconds = [], time.time(), {}
    while len(seconds) < len(running):
        seconds |= {name: time.time() - begun for name, (process, _) in running.items() if name not in seconds and process.poll() is not None}
        time.sleep(0.2)
    for name, (process, out) in running.items():
        code = process.returncode
        out.close()
        text = Path(out.name).read_text(encoding="utf-8", errors="replace")
        print(f"{'FAIL' if code else 'PASS'}  {seconds[name]:4.0f} s  {name}" + (f"  ({text.splitlines()[-1]})" if name.startswith("unit") and text else ""), flush=True)
        if code:
            failed.append(f"{name}:\n{text[-3000:]}")
    print(f"{len(names)} unit tests, {SEQUENCES} random sequences")
    return failed


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lock", metavar="VERSION", help="only on David's word, for example 1.0")
    given = parser.parse_args()
    start, now = time.time(), current()
    folder = Path(tempfile.mkdtemp(prefix="cg"))  # short: Windows allows only 260 characters in a path
    problems = run_all(folder)
    if not given.lock:
        locked = json.loads(LOCK.read_text(encoding="utf-8"))["locked"] if LOCK.exists() else {}
        print(f"lock: {len(locked)} entries" if locked else "lock: nothing is locked yet")
        problems += [f"locked, but {'changed' if name in now else 'removed'}: {name}" for name, value in locked.items() if now.get(name) != value]
    print(f"{time.time() - start:.0f} s")
    if problems:
        print(f"\nNOT PASSED; evidence in {folder}\n" + "\n".join(problems))
        sys.exit(1)
    shutil.rmtree(folder, ignore_errors=True)
    if given.lock:
        LOCK.write_text(json.dumps({"version": given.lock, "date": date.today().isoformat(), "locked": now}, indent=1, ensure_ascii=False) + "\n",
                        encoding="utf-8", newline="\n")
        print(f"locked as {given.lock}: {len(now)} entries")
    print("GOLD STANDARD PASSED")


if __name__ == "__main__":
    main()
