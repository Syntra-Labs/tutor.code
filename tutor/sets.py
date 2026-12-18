"""Problem-set management for Syntra Tutor -- git/plugin-directory model.

A *problem set* is a git repository cloned into
``~/.local/share/tutor/problem_sets/<name>`` (the plugin-directory pattern:
clone to install, ``git pull`` to update, ``rm -rf`` to remove, rename to
hide). This module is a thin delegation layer over git and the filesystem --
versioning, rollback, and updates come from git, not bespoke code:

- ``list_sets()``       -- read-only discovery (system + cloned + archived)
- ``add_set(src)``      -- ``git clone`` a set repo (or copy a plain local dir)
- ``pull_sets(name?)``  -- ``git pull --ff-only`` in cloned set(s)
- ``remove_set(name)``  -- delete the cloned dir (re-clone to restore)
- ``archive_set(...)``  -- hide reversibly: rename the clone under
  ``problem_sets/.archive/<name>``; system sets are hidden via the
  ``archived_sets`` config flag instead of being moved
- ``unarchive_set(...)``-- rename back / clear the flag

Visibility is presence-based (see ``tutor.state.visible_problem_set_identifiers``):
a cloned set under ``problem_sets/`` is visible, one under ``.archive/`` (or
absent) is not. The builtin set lives in the tutor repo checkout and the user
set is the ``tutor pull`` mirror (``tutor/sync.py``); neither is installable
or removable through this API, only hideable/restorable via the flag.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from tutor.catalog import BUILTIN_PROBLEMS, USER_PROBLEMS
from tutor.state import SETS_ROOT, get_config, problem_set_root, update_config, visible_problem_set_identifiers

ARCHIVE_ROOT = SETS_ROOT / ".archive"
MANIFEST_PATH = ARCHIVE_ROOT / ".manifest.json"  # legacy: origin of archived arbitrary-path sets


def _count_problems(root: Path) -> int:
    if not root.exists():
        return 0
    return sum(1 for d in root.iterdir() if d.is_dir() and (d / "problem.json").exists())


def _is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def _archived_system() -> List[str]:
    return list(get_config().get("archived_sets") or [])


def _set_archived_system(names: List[str]) -> None:
    update_config({"archived_sets": list(dict.fromkeys(names))})


def _load_manifest() -> Dict[str, str]:
    try:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(manifest: Dict[str, str]) -> None:
    ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _git_text(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=120)


def list_sets() -> List[Dict[str, Any]]:
    sets: List[Dict[str, Any]] = []
    seen = set()

    def add(name: str, path: Path, kind: str, enabled: bool, archived: bool = False, git: bool = False) -> None:
        key = str(path)
        if key in seen:
            return
        seen.add(key)
        sets.append(
            {
                "name": name,
                "path": key,
                "kind": kind,
                "enabled": enabled,
                "archived": archived,
                "problems": _count_problems(path),
                "git": git,
            }
        )

    visible_system = {i for i in visible_problem_set_identifiers() if i in ("builtin", "user")}
    add("builtin", BUILTIN_PROBLEMS, "system", "builtin" in visible_system, archived="builtin" not in visible_system)
    add("user", USER_PROBLEMS, "system", "user" in visible_system, archived="user" not in visible_system)

    if SETS_ROOT.exists():
        for child in sorted(SETS_ROOT.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                add(child.name, problem_set_root(child), "external", True, git=_is_git_repo(child))
    # Legacy arbitrary-path roots registered by older versions.
    for raw in get_config().get("problem_set_dirs") or []:
        path = Path(raw).expanduser()
        add(path.name or raw, path, "external", True, git=_is_git_repo(path))
    if ARCHIVE_ROOT.exists():
        for child in sorted(ARCHIVE_ROOT.iterdir()):
            if child.is_dir():
                add(child.name, problem_set_root(child), "external", False, archived=True, git=_is_git_repo(child))
    return sets


def resolve_set(name_or_path: str) -> Optional[Dict[str, Any]]:
    target = str(name_or_path)
    resolved = str(Path(name_or_path).expanduser())
    for entry in list_sets():
        if target in (entry["name"], entry["path"]) or resolved == entry["path"]:
            return entry
    return None


def _resolve_archived_external(name_or_path: str) -> Optional[Dict[str, Any]]:
    """Find an archived cloned set by name or archive path."""
    target = str(name_or_path)
    resolved = str(Path(name_or_path).expanduser())
    for entry in list_sets():
        if entry["kind"] != "external" or not entry.get("archived"):
            continue
        if target in (entry["name"], entry["path"]) or resolved == entry["path"]:
            return entry
    return None


def _require_clone(entry: Dict[str, Any], action: str) -> Path:
    """Clone dir for an external set; refuse system/legacy-arbitrary sets."""
    if entry["kind"] == "system":
        raise ValueError(
            f"'{entry['name']}' is a system set: it cannot be {action}, only "
            f"archived/unarchived (`tutor sets archive {entry['name']}`)."
        )
    clone = ARCHIVE_ROOT / entry["name"] if entry.get("archived") else SETS_ROOT / entry["name"]
    if not clone.exists():
        raise ValueError(
            f"'{entry['name']}' is not a cloned set under {SETS_ROOT}; "
            f"manage its directory manually: {entry['path']}"
        )
    return clone


def _derive_name(source: str) -> str:
    raw = str(source).rstrip("/")
    base = re.split(r"[/:]", raw)[-1]
    return base.removesuffix(".git")


def add_set(source: str, name: Optional[str] = None) -> Dict[str, Any]:
    """Install a set: ``git clone`` (or copy a plain local directory)."""
    dest_name = name or _derive_name(source)
    if not dest_name or dest_name in (".", "..") or "/" in dest_name or ":" in dest_name:
        raise ValueError(f"Invalid set name {dest_name!r}; pass an explicit name.")
    dest = SETS_ROOT / dest_name
    if dest.exists():
        raise ValueError(f"Problem set '{dest_name}' is already installed at {dest} (see `tutor sets list`).")

    SETS_ROOT.mkdir(parents=True, exist_ok=True)
    local = Path(source).expanduser()
    if local.is_dir():
        if _is_git_repo(local):
            proc = subprocess.run(["git", "clone", str(local), str(dest)], capture_output=True, text=True, timeout=120)
        else:
            shutil.copytree(local, dest)
            proc = None
    else:
        proc = subprocess.run(["git", "clone", str(source), str(dest)], capture_output=True, text=True, timeout=300)
    if proc is not None and proc.returncode != 0:
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise ValueError(f"git clone failed: {tail[-1] if tail else 'unknown error'}")

    root = problem_set_root(dest)
    return {
        "name": dest_name,
        "path": str(root),
        "kind": "external",
        "enabled": True,
        "archived": False,
        "problems": _count_problems(root),
        "git": _is_git_repo(dest),
    }


def pull_sets(name: Optional[str] = None) -> List[Dict[str, Any]]:
    """``git pull --ff-only`` in one cloned set, or every cloned set."""
    if name:
        targets = [SETS_ROOT / Path(name).name]
        if not targets[0].exists():
            raise ValueError(f"No installed problem set named {name!r} (see `tutor sets list`).")
    elif SETS_ROOT.exists():
        targets = [d for d in sorted(SETS_ROOT.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    else:
        targets = []

    results = []
    for d in targets:
        entry = {"name": d.name, "path": str(d), "ok": False, "skipped": False, "message": ""}
        if not _is_git_repo(d):
            entry.update(skipped=True, message="not a git repo (plain directory)")
        else:
            remotes = _git_text(["remote"], d)
            if not (remotes.stdout or "").strip():
                entry.update(skipped=True, message="no git remote configured")
            else:
                proc = _git_text(["pull", "--ff-only"], d)
                lines = [ln for ln in (proc.stdout + proc.stderr).splitlines() if ln.strip()]
                entry.update(ok=proc.returncode == 0, message=lines[-1] if lines else "")
        results.append(entry)
    return results


def remove_set(name_or_path: str, delete: bool = True) -> Dict[str, Any]:
    """Delete a cloned set's directory (re-clone to restore; git is the backup).

    ``delete`` is accepted for backward compatibility and ignored: removing
    a cloned set always deletes its directory.
    """
    entry = resolve_set(name_or_path)
    if entry is None:
        raise ValueError(f"Unknown problem set: {name_or_path!r} (try `tutor sets list`)")
    clone = _require_clone(entry, "removed")
    root = SETS_ROOT.resolve()
    try:
        clone.resolve().relative_to(root)
    except ValueError:
        raise ValueError(f"Refusing to delete {clone}: only sets under {root} can be removed.")
    was_archived = bool(entry.get("archived"))
    shutil.rmtree(clone)
    if was_archived:
        manifest = _load_manifest()
        manifest.pop(entry["name"], None)
        _save_manifest(manifest)
    entry["problems"] = 0
    entry["enabled"] = False
    entry["archived"] = False
    return entry


def archive_set(name_or_path: str) -> Dict[str, Any]:
    """Hide a set reversibly: rename its clone under ``.archive/`` (files kept).

    System sets are hidden via the ``archived_sets`` flag; their directories
    (repo checkout / pull mirror) are never moved.
    """
    entry = resolve_set(name_or_path)
    if entry is None:
        raise ValueError(f"Unknown problem set: {name_or_path!r} (try `tutor sets list`)")
    if entry.get("archived"):
        raise ValueError(f"'{entry['name']}' is already archived (see `tutor sets list`).")

    if entry["kind"] == "system":
        _set_archived_system(_archived_system() + [entry["name"]])
        entry["enabled"] = False
        entry["archived"] = True
        return entry

    clone = _require_clone(entry, "archived")
    dest = ARCHIVE_ROOT / entry["name"]
    if dest.exists():
        raise ValueError(
            f"'{entry['name']}' is already in the archive ({dest}); "
            f"unarchive or remove it first (`tutor sets unarchive {entry['name']}`)."
        )
    ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.move(str(clone), str(dest))
    entry["path"] = str(problem_set_root(dest))
    entry["enabled"] = False
    entry["archived"] = True
    return entry


def unarchive_set(name_or_path: str) -> Dict[str, Any]:
    """Restore an archived set: rename its clone back / clear the system flag."""
    target = str(name_or_path)
    resolved = str(Path(name_or_path).expanduser())
    for entry in list_sets():
        if entry["kind"] != "system" or not entry.get("archived"):
            continue
        if target in (entry["name"], entry["path"]) or resolved == entry["path"]:
            _set_archived_system([n for n in _archived_system() if n != entry["name"]])
            entry["enabled"] = True
            entry["archived"] = False
            return entry

    entry = _resolve_archived_external(name_or_path)
    if entry is None:
        raise ValueError(f"No archived problem set matches {name_or_path!r} (try `tutor sets list`).")

    src = ARCHIVE_ROOT / entry["name"]
    dest = SETS_ROOT / entry["name"]
    if dest.exists():
        raise ValueError(
            f"Cannot restore '{entry['name']}': {dest} already exists "
            "(a new copy was installed while it was archived). "
            "Remove that copy first, or delete the archived one "
            f"(`tutor sets remove {entry['name']}`)."
        )
    SETS_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    manifest = _load_manifest()
    manifest.pop(entry["name"], None)
    _save_manifest(manifest)

    entry["path"] = str(problem_set_root(dest))
    entry["enabled"] = True
    entry["archived"] = False
    return entry
