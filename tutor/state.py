import os
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional

STATE_DIR = Path.home() / ".local" / "share" / "tutor"
STATE_FILE = STATE_DIR / "progress.json"
CONFIG_FILE = STATE_DIR / "config.json"
USER_PROBLEMS = STATE_DIR / "problems"
BUILTIN_PROBLEMS = Path(__file__).resolve().parent.parent / "problems"
SETS_ROOT = STATE_DIR / "problem_sets"

DEFAULT_CONFIG = {
    "workspace_dir": str(Path.home() / "tutor-workspace"),
    "default_lang": "cpp",
    "remote_url": "https://github.com/Syntra-Labs/tutor.git",
    "distributed_node": None,  # Optional remote evaluator endpoint
    # Visibility (presence model): builtin/user (unless named in the legacy
    # "archived_sets" flag) plus every set cloned under problem_sets/.
    # The old positive-list key "visible_problem_sets" is honored only as a
    # deprecated fallback when present. See visible_problem_set_identifiers.
    "taskwarrior": True,  # Auto-create a taskwarrior task on `tutor pick`, complete it on success
}

def get_config() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        with open(CONFIG_FILE, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        return DEFAULT_CONFIG.copy()
    try:
        with open(CONFIG_FILE, "r") as f:
            data = json.load(f)
            merged = DEFAULT_CONFIG.copy()
            merged.update(data)
            return merged
    except Exception:
        return DEFAULT_CONFIG.copy()

def update_config(updates: Dict[str, Any]):
    config = get_config()
    config.update(updates)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=2)

def _has_problems(root) -> bool:
    root = Path(root)
    return root.is_dir() and any(
        d.is_dir() and (d / "problem.json").exists() for d in root.iterdir()
    )


def problem_set_root(path) -> Path:
    """Effective catalog root for a cloned set dir.

    A set repo may lay problems out either directly (``<set>/<id>/problem.json``)
    or under a ``problems/`` subdir (``<set>/problems/<id>/problem.json``, the
    tutor-repo layout). Return whichever level holds the problems.
    """
    path = Path(path)
    if _has_problems(path):
        return path
    sub = path / "problems"
    return sub if _has_problems(sub) else path


def visible_problem_set_identifiers() -> list:
    """Effective list of visible problem sets (presence model).

    Canonical identifiers are ``"builtin"``/``"user"`` for system sets and
    absolute paths for external sets.

    - ``visible_problem_sets`` key absent (the current model): builtin + user
      (minus any named in the legacy ``archived_sets`` flag, which remains
      how bundled sets are hidden) plus every set present under
      ``problem_sets/`` -- presence *is* the positive selection; clone to
      install, remove/rename to hide. Legacy ``problem_set_dirs`` roots are
      still honored for arbitrary-path sets registered by older versions.
    - ``visible_problem_sets`` key present (deprecated fallback for configs
      written by the previous positive-list model): positives only, ``"*"``
      expands to all known sets, ``"!entry"`` subtracts, negation-only lists
      start from all known sets, empty list hides everything.
    """
    config = get_config()
    legacy_paths = [str(Path(p).expanduser()) for p in config.get("problem_set_dirs") or []]
    archived_system = set(config.get("archived_sets") or [])

    raw = config.get("visible_problem_sets")
    if raw is None:
        # Presence model: system sets (unless flagged archived) + every set
        # cloned under problem_sets/ + legacy registered roots.
        ids = [n for n in ("builtin", "user") if n not in archived_system]
        if SETS_ROOT.exists():
            for child in sorted(SETS_ROOT.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    ids.append(str(problem_set_root(child)))
        return list(dict.fromkeys(ids + legacy_paths))
    if not raw:
        return []

    discovered_by_name = {}
    if SETS_ROOT.exists():
        for child in SETS_ROOT.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                discovered_by_name[child.name] = str(problem_set_root(child))
    for p in legacy_paths:
        discovered_by_name.setdefault(Path(p).name, p)
    discovered_paths = list(dict.fromkeys(discovered_by_name.values()))
    # All known sets (used for "*" and negation-only lists). The presence of
    # visible_problem_sets supersedes legacy archived_sets, so no exclusions.
    all_known = list(dict.fromkeys(["builtin", "user"] + discovered_paths + legacy_paths))

    def canonical(entry):
        entry = str(entry).strip()
        if entry in ("builtin", "user"):
            return entry
        if "/" not in entry and entry in discovered_by_name:
            return discovered_by_name[entry]
        return str(Path(entry).expanduser())

    def expand(entry):
        if str(entry).strip() == "*":
            return list(all_known)
        return [canonical(entry)]

    positives, negatives = [], []
    for entry in raw:
        text = str(entry).strip()
        if not text:
            continue
        if text.startswith("!"):
            negatives.extend(expand(text[1:]))
        else:
            positives.extend(expand(text))

    effective = list(dict.fromkeys(positives)) if positives else list(all_known)
    negated = set(negatives)
    return [i for i in effective if i not in negated]


def load_problem_spec(prob_dir, meta=None) -> str:
    """Resolve a problem's prose statement.

    Source of truth is the Markdown file beside ``problem.json``
    (``README.md``, then ``spec.md``); a legacy embedded ``spec`` field in
    the JSON (older/upstream problems) is the fallback. Typed fields stay
    in ``problem.json`` -- prose and metadata are separate files.
    """
    prob_dir = Path(prob_dir)
    for name in ("README.md", "spec.md"):
        f = prob_dir / name
        if f.exists():
            try:
                text = f.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                text = ""
            if text:
                return text
    return str((meta or {}).get("spec") or "")


def visible_problem_set_paths() -> list:
    """Filesystem roots for the visible problem sets, in catalog order."""
    system_paths = {"builtin": BUILTIN_PROBLEMS, "user": USER_PROBLEMS}
    paths = []
    for identifier in visible_problem_set_identifiers():
        path = system_paths.get(identifier) or Path(identifier).expanduser()
        if path not in paths:
            paths.append(path)
    return paths


def get_progress() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return {}
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def mark_solved(
    problem_id: str,
    lang: str,
    runtime_ms: float = 0.0,
    cycles_per_op: float = 0.0,
    code_bytes: int = 0,
):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    progress = get_progress()
    if problem_id not in progress:
        progress[problem_id] = {}

    prev = progress[problem_id].get(lang, {})
    best_cycles = cycles_per_op
    if prev.get("cycles_per_op", 0.0) > 0.0 and cycles_per_op > 0.0:
        best_cycles = min(prev["cycles_per_op"], cycles_per_op)

    progress[problem_id][lang] = {
        "status": "solved",
        "runtime_ms": round(runtime_ms, 3),
        "cycles_per_op": round(best_cycles, 3),
        "code_bytes": code_bytes,
        "solved_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(STATE_FILE, "w") as f:
        json.dump(progress, f, indent=2)

def is_solved(problem_id: str, lang: Optional[str] = None) -> bool:
    progress = get_progress()
    p = progress.get(problem_id, {})
    if lang:
        return p.get(lang, {}).get("status") == "solved"
    return any(details.get("status") == "solved" for details in p.values())
