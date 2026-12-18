import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from tutor import __version__
from tutor.catalog import ProblemCatalog
from tutor.ledger import digest_files
from tutor.runner import TestRunner
from tutor.scoreboard import (
    LEADERBOARD_FILE,
    load_leaderboard,
    merge_scoreboard_entries,
    verify_pr_isolation,
)
from tutor.state import get_config, get_progress, load_problem_spec, update_config
from tutor.sync import SyncManager
from tutor.workspace import WorkspaceManager

# ANSI formatting helpers
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
MAGENTA = "\033[95m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

REPO_ROOT = Path(__file__).resolve().parent.parent
LGCC_BIN = REPO_ROOT / "bin" / "lgcc"



def resolve_editor():
    """Prefer $VISUAL / $EDITOR, then tutor config, then plain vim."""
    return (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or os.environ.get("TUTOR_EDITOR")
        or get_config().get("editor")
        or "vim"
    )


def _truncate(text, max_len):
    """Shorten *text* to at most *max_len* chars, ending with '...' if cut."""
    text = str(text or "")
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return "." * max_len
    return text[: max_len - 3].rstrip() + "..."


def _taskwarrior_cmd(args):
    try:
        return subprocess.run(
            ["task", "rc.confirm=off", *args],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return None


def _problem_tag(problem):
    raw = str(problem.get("id", "problem")).split("-")[0] or "problem"
    # Team Tortoise ids (ttNNN) already carry their prefix; tag them as-is.
    if raw.startswith("tt") and raw[2:].isdigit():
        return raw
    return "kata-" + raw


def _taskwarrior_tasks(tag, extra_filter=None):
    args = [f"+{tag}"] + (extra_filter or []) + ["export"]
    proc = _taskwarrior_cmd(args)
    if proc is None or proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _taskwarrior_ensure_task(problem):
    """Create a taskwarrior task when the learner commits to a problem (`tutor pick`)."""
    if not get_config().get("taskwarrior", True):
        return
    tag = _problem_tag(problem)
    if _taskwarrior_tasks(tag) or _taskwarrior_tasks(tag, ["status:completed"]):
        return
    title = problem.get("title") or problem.get("id", "problem")
    _taskwarrior_cmd(
        ["add", f"tutor: {title} ({problem.get('id', '')})", "+tutor", f"+{tag}"]
    )


def _taskwarrior_mark_done(problem):
    """Complete the matching taskwarrior task(s) once the harness passes."""
    if not get_config().get("taskwarrior", True):
        return
    tag = _problem_tag(problem)
    for task in _taskwarrior_tasks(tag, ["status:pending"]):
        uuid = task.get("uuid")
        if uuid:
            _taskwarrior_cmd([uuid, "done"])


def cmd_list(args):
    catalog = ProblemCatalog()
    problems = catalog.list_problems()

    if not problems:
        print(f"{YELLOW}No problem sets found. Run 'tutor pull' to fetch problem sets.{RESET}")
        return 0

    if getattr(args, "track", None):
        q = args.track.lower()
        problems = [
            p for p in problems
            if q in p.get("track", "").lower() or q in p.get("category", "").lower()
        ]

    if getattr(args, "unlocked", False):
        problems = [p for p in problems if p.get("unlocked", True)]

    # Titles are truncated (with "...") so the table keeps a fixed width;
    # `tutor <problem_id>` shows the full title/spec for any problem.
    # Visible prefix before TITLE: status(10) + id(32) + diff(8) + deps(16)
    # plus 4 separating spaces = 70 columns.
    term_width = shutil.get_terminal_size(fallback=(108, 24)).columns
    title_budget = max(12, min(48, term_width - 70))
    line_width = 70 + title_budget

    print(f"\n{BOLD}{CYAN}=== SYNTRA TUTOR — ATOMIC PROBLEM CATALOG ({len(problems)} problems) ==={RESET}\n")
    header = f"{'STATUS':<12} {'ID':<32} {'DIFF':<8} {'PREREQS':<16} {'TITLE'}"
    print(f"{BOLD}{header}{RESET}")
    print("-" * line_width)

    current_track = None
    for p in problems:
        track = p.get("track", p.get("category", "Systems"))
        if track != current_track:
            current_track = track
            print(f"\n{BOLD}{MAGENTA}▸ {current_track}{RESET}")

        solved = p.get("solved", False)
        unlocked = p.get("unlocked", True)
        if solved:
            status = f"{GREEN}✓ SOLVED  {RESET}"
        elif unlocked:
            status = f"{CYAN}○ READY   {RESET}"
        else:
            status = f"{DIM}🔒 LOCKED {RESET}"

        pid = p.get("id", "")
        diff = p.get("difficulty", "Medium")
        diff_color = GREEN if diff == "Easy" else (YELLOW if diff == "Medium" else RED)
        deps = p.get("depends_on", [])
        dep_short = ",".join(d.split("-")[0] for d in deps) if deps else "—"
        title = _truncate(p.get("title", pid), title_budget)

        print(f"{status} {BOLD}{_truncate(pid, 32):<32}{RESET} {diff_color}{diff:<8}{RESET} {DIM}{dep_short:<16}{RESET} {title}")

    print("\n" + "-" * line_width)
    solved_cnt = sum(1 for p in problems if p.get("solved", False))
    unlocked_cnt = sum(1 for p in problems if p.get("unlocked", True) and not p.get("solved", False))
    print(
        f"{GREEN}✓ {solved_cnt} Solved{RESET}  |  {CYAN}○ {unlocked_cnt} Ready to Pick{RESET}  |  "
        f"{DIM}Full title/spec: 'tutor <id>'  |  Work: 'tutor pick <id>' / 'tutor test <id>'  |  'tutor dag' / 'tutor scoreboard'{RESET}\n"
    )
    return 0


def _show_problem(problem_id):
    """Full (untruncated) details for one problem: `tutor <problem_id>`."""
    problem = ProblemCatalog().get_problem(str(problem_id))
    if not problem:
        print(f"{RED}Error: Problem '{problem_id}' not found. Run 'tutor list' to see available problems.{RESET}")
        return 1

    pid = problem.get("id", "")
    if problem.get("solved"):
        status = f"{GREEN}✓ SOLVED{RESET}"
    elif problem.get("unlocked", True):
        status = f"{CYAN}○ READY{RESET}"
    else:
        status = f"{DIM}🔒 LOCKED{RESET}"

    print(f"\n{BOLD}{CYAN}{problem.get('title', pid)}{RESET}")
    print(f"{BOLD}{pid}{RESET}  {status}")
    print(f"  Difficulty : {problem.get('difficulty', 'Medium')}")
    print(f"  Track      : {problem.get('track', problem.get('category', 'Systems'))}")
    deps = problem.get("depends_on") or []
    print(f"  Prereqs    : {', '.join(deps) if deps else '— (none)'}")
    if problem.get("missing_deps"):
        print(f"{YELLOW}  Missing prereqs (not yet solved): {', '.join(problem['missing_deps'])}{RESET}")
    tags = problem.get("tags") or []
    if tags:
        print(f"  Tags       : {', '.join(tags)}")
    langs = problem.get("languages") or []
    if langs:
        print(f"  Languages  : {', '.join(langs)}")
    progress = problem.get("progress") or {}
    for lang, det in progress.items():
        if isinstance(det, dict) and det.get("status") == "solved":
            print(
                f"{GREEN}  Solved ({lang}):{RESET} runtime {det.get('runtime_ms', '?')}ms, "
                f"cycles/op {det.get('cycles_per_op', '?')}, {det.get('code_bytes', '?')} bytes"
            )

    spec = (problem.get("spec") or "").strip()
    if not spec:
        readme = Path(problem.get("dir", "")) / "README.md"
        if readme.exists():
            spec = readme.read_text(encoding="utf-8", errors="ignore").strip()
    if spec:
        print(f"\n{BOLD}Spec:{RESET}\n{spec}")

    print(f"\nWork on it:  {BOLD}tutor pick {pid}{RESET}   Test it:  {BOLD}tutor test {pid}{RESET}\n")
    return 0


def cmd_show(args):
    """Show full details for a problem (`tutor show <id>` == `tutor <id>`)."""
    return _show_problem(getattr(args, "problem_id", "") or "")


def cmd_dag(args):
    """Displays the Prerequisite Skill-Tree DAG grouped by Track."""
    catalog = ProblemCatalog()
    problems = catalog.list_problems()
    prob_map = {p["id"]: p for p in problems}

    # Build children map
    children_map = {p["id"]: [] for p in problems}
    for p in problems:
        for dep in p.get("depends_on", []):
            if dep in children_map:
                children_map[dep].append(p["id"])

    print(f"\n{BOLD}{CYAN}=== PREREQUISITE SKILL-TREE DAG ({len(problems)} PROBLEMS) ==={RESET}\n")
    current_track = None
    for p in problems:
        track = p.get("track", p.get("category", "Systems"))
        if track != current_track:
            current_track = track
            print(f"\n{BOLD}{MAGENTA}━━━ {current_track} ━━━{RESET}")

        pid = p["id"]
        num = pid.split("-")[0]
        solved = p.get("solved", False)
        unlocked = p.get("unlocked", True)
        icon = f"{GREEN}✓{RESET}" if solved else (f"{CYAN}○{RESET}" if unlocked else f"{DIM}🔒{RESET}")

        deps = [d.split("-")[0] for d in p.get("depends_on", [])]
        unlocks = [c.split("-")[0] for c in children_map.get(pid, [])]
        dep_str = f"requires [{', '.join(deps)}]" if deps else "root primitive"
        unlock_str = f" ──► unlocks [{', '.join(unlocks)}]" if unlocks else ""

        print(f"  {icon} {BOLD}[{num}]{RESET} {_truncate(p.get('title', pid), 48):<48} {DIM}({dep_str}{unlock_str}){RESET}")
    print()
    return 0


def cmd_learning_next(args):
    path = get_config().get("learning_path", [])
    problems = ProblemCatalog().list_problems()
    by_id = {p["id"]: p for p in problems}
    chosen = next((by_id[pid] for pid in path if pid in by_id and not by_id[pid].get("solved")), None)
    if chosen is None:
        candidates = [p for p in problems if not p.get("solved")]
        if not candidates:
            print(f"{GREEN}✓ All available problems are solved.{RESET}")
            return 0
        difficulty = {"Easy": 0, "Medium": 1, "Hard": 2}
        chosen = min(candidates, key=lambda p: (
            len(p.get("missing_deps", [])),
            difficulty.get(p.get("difficulty"), 1),
            p.get("id", ""),
        ))
    print(f"{BOLD}{CYAN}Suggested next problem:{RESET} {chosen['id']} — {chosen.get('title', '')}")
    if chosen.get("missing_deps"):
        print(f"{YELLOW}Advisory prerequisite gaps: {', '.join(chosen['missing_deps'])}{RESET}")
    print(f"Open it with: tutor pick {chosen['id']}")
    return 0


def cmd_learning_path(args):
    config = get_config()
    path = list(config.get("learning_path", []))
    problems = ProblemCatalog().list_problems()
    by_id = {p["id"]: p for p in problems}
    if args.set_ids is not None:
        unknown = [pid for pid in args.set_ids if pid not in by_id]
        if unknown:
            print(f"{RED}Unknown problem ID(s): {', '.join(unknown)}{RESET}")
            return 1
        path = list(dict.fromkeys(args.set_ids))
    elif args.add_id:
        if args.add_id not in by_id:
            print(f"{RED}Unknown problem ID: {args.add_id}{RESET}")
            return 1
        if args.add_id not in path:
            path.append(args.add_id)
    elif args.remove_id:
        path = [pid for pid in path if pid != args.remove_id]
    if args.set_ids is not None or args.add_id or args.remove_id:
        update_config({"learning_path": path})
    if not path:
        print("Your learning path is empty. Set one with: tutor path --set ID ID ...")
        return 0
    print(f"{BOLD}{CYAN}Your learning path{RESET}")
    for index, pid in enumerate(path, 1):
        problem = by_id[pid]
        status = f"{GREEN}✓ solved{RESET}" if problem.get("solved") else f"{CYAN}○ pending{RESET}"
        print(f"{index:>2}. {status}  {pid} — {problem.get('title', '')}")
    print("\n`tutor next` recommends the first unsolved item in this path.")
    return 0


def cmd_pick(args):
    catalog = ProblemCatalog()
    problem = catalog.get_problem(args.problem_id)
    if not problem:
        print(f"{RED}Error: Problem '{args.problem_id}' not found. Run 'tutor list' to see available problems.{RESET}")
        return 1

    # Prerequisites guide sequencing; they never block learner access.
    if problem.get("missing_deps"):
        print(
            f"\n{YELLOW}Prerequisite note:{RESET} this problem references "
            f"{', '.join(problem['missing_deps'])}. Review them first or continue.\n"
        )

    config = get_config()
    lang = args.lang or (problem.get("languages") or [config.get("default_lang", "cpp")])[0]

    workspace = WorkspaceManager()
    solution_path, readme_path = workspace.scaffold(problem, lang=lang)
    _taskwarrior_ensure_task(problem)

    print(f"\n{GREEN}✓ Prepared workspace for {BOLD}{problem.get('title', problem['id'])}{RESET}")
    if problem.get("depends_on"):
        print(f"  • Prereqs  : {DIM}{', '.join(problem['depends_on'])}{RESET}")
    print(f"  • Spec     : {CYAN}{readme_path}{RESET}")
    print(f"  • Solution : {BOLD}{GREEN}{solution_path}{RESET}\n")

    if not args.no_edit:
        editor = resolve_editor()
        print(f"{DIM}Opening {editor} {solution_path}...{RESET}\n")
        subprocess.call([*shlex.split(editor), str(solution_path)])

    return 0


def _resolve_target_problem_id(explicit_id):
    if explicit_id:
        return explicit_id
    cwd = Path.cwd()
    if (cwd / "problem.json").exists():
        return cwd.name
    config = get_config()
    ws_root = Path(config["workspace_dir"])
    if ws_root.exists():
        dirs = [d for d in ws_root.iterdir() if d.is_dir()]
        if dirs:
            dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
            return dirs[0].name
    return None


def cmd_test(args):
    catalog = ProblemCatalog()
    target_id = _resolve_target_problem_id(args.problem_id)

    if not target_id:
        print(f"{RED}Error: Please specify problem ID to test (e.g. 'tutor test 002'){RESET}")
        return 1

    problem = catalog.get_problem(target_id)
    if not problem:
        print(f"{RED}Error: Problem '{target_id}' not found.{RESET}")
        return 1

    config = get_config()
    lang = args.lang or (problem.get("languages") or [config.get("default_lang", "cpp")])[0]
    sub_dir = Path(args.submission_dir) if getattr(args, "submission_dir", None) else None

    print(f"\n⚡ Running locked test harness for {BOLD}{problem.get('title', problem['id'])}{RESET} [{lang}]...")
    runner = TestRunner()
    success, log, runtime_ms, metrics = runner.run_test(
        problem, lang=lang, submission_dir=sub_dir, compile_timeout=getattr(args, "compile_timeout", 25),
        remote=getattr(args, "remote", None),
    )

    print("\n" + "=" * 68)
    print(log)
    print("=" * 68)

    testcases = metrics.get("testcases") or []
    if testcases:
        print(f"\n{BOLD}Testcases ({len(testcases)} evaluated):{RESET}")
        for idx, tc in enumerate(testcases, 1):
            passed = tc.get("passed", False)
            mark = f"{GREEN}✓ PASS{RESET}" if passed else f"{RED}✗ FAIL{RESET}"
            inp = tc.get("input", "")
            out = tc.get("output", "")
            exp = tc.get("expected", "")
            print(f"  Case {idx}: {mark}  {CYAN}{inp}{RESET}")
            if not passed:
                print(f"    • Actual Output:   {RED}{out}{RESET}")
                print(f"    • Expected Output: {GREEN}{exp}{RESET}")

    if success:
        _taskwarrior_mark_done(problem)
        vec = metrics.get("scoreboard") or [100.0, 0.0, 0]
        print(f"\n{GREEN}{BOLD}✓ ALL TESTS PASSED!{RESET} ({runtime_ms:.2f}ms)")
        print(
            f"  {CYAN}Autolab Scoreboard Metrics:{RESET} "
            f"Score={BOLD}{vec[0]:.1f}{RESET} | "
            f"Cycles/Op={BOLD}{vec[1]:.2f}{RESET} | "
            f"Code Bytes={BOLD}{vec[2]} B{RESET}"
        )
        print(f"{GREEN}Problem marked as SOLVED in your local ledger.{RESET}\n")
        return 0
    else:
        print(f"\n{RED}{BOLD}✗ TESTS FAILED.{RESET} (Autolab scoreboard entry suppressed until 100% pass)\n")
        return 1


def cmd_submit(args):
    """
    Runs local verification and copies the passing solution into `submissions/<user>/<problem_id>/solution.hpp`
    so the student can open a PR to appear on the public GitHub Pages Autolab Scoreboard.
    """
    catalog = ProblemCatalog()
    target_id = _resolve_target_problem_id(args.problem_id)
    if not target_id:
        print(f"{RED}Error: Please specify problem ID to submit (e.g. 'tutor submit 002 --user <github_user>'){RESET}")
        return 1

    problem = catalog.get_problem(target_id)
    if not problem:
        print(f"{RED}Error: Problem '{target_id}' not found.{RESET}")
        return 1

    config = get_config()
    lang = args.lang or (problem.get("languages") or [config.get("default_lang", "cpp")])[0]
    user = args.user or os.environ.get("GITHUB_ACTOR") or os.environ.get("USER", "student")

    runner = TestRunner()
    success, log, runtime_ms, metrics = runner.run_test(problem, lang=lang)
    if not success:
        print(f"{RED}✗ Cannot submit '{problem['id']}': solution failed local verification.{RESET}\n{log}")
        return 1

    ws_prob_dir = Path(config["workspace_dir"]) / problem["id"]
    sol_src = ws_prob_dir / ("solution.sh" if lang == "sh" else "solution.hpp")
    if not sol_src.exists():
        print(f"{RED}Error: Solution file not found at {sol_src}{RESET}")
        return 1

    dest_dir = REPO_ROOT / "submissions" / user / problem["id"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(sol_src, dest_dir / sol_src.name)

    # Also record on local leaderboard if --local-board is passed
    if getattr(args, "update_board", False):
        merge_scoreboard_entries(
            [
                {
                    "user": user,
                    "problem_id": problem["id"],
                    "lang": lang,
                    "score": metrics["score"],
                    "scoreboard": metrics["scoreboard"],
                    "submitted_at": datetime.now(timezone.utc).isoformat(),
                    "problem_hash": problem_digest(problem),
                    "solution_sha256": digest_files([sol_src]),
                }
            ]
        )

    vec = metrics["scoreboard"]
    print(f"\n{GREEN}{BOLD}✓ Staged verified submission for {problem['id']}!{RESET}")
    print(f"  • Path       : {CYAN}{dest_dir / sol_src.name}{RESET}")
    print(f"  • Scoreboard : Score={vec[0]:.1f}, Cycles/Op={vec[1]:.2f}, Bytes={vec[2]} B")
    print(f"  • Next Step  : {DIM}git add submissions/{user}/{problem['id']} && git commit -m 'solve {problem['id']}' && git push{RESET}\n")
    return 0


def problem_digest(problem):
    """Binds a claim to the exact problem and locked harness it was graded against."""
    root = Path(problem["dir"])
    return digest_files((p for p in root.rglob("*") if p.is_file()), root=root)


def cmd_scoreboard(args):
    """Displays the Autolab Scoreboard (global standings or per-problem multi-metric table)."""
    board = load_leaderboard()
    catalog = ProblemCatalog()

    if getattr(args, "problem", None):
        prob = catalog.get_problem(args.problem)
        if not prob:
            print(f"{RED}Error: Problem '{args.problem}' not found.{RESET}")
            return 1
        pid = prob["id"]
        rows = board.get("problems", {}).get(pid, [])
        colspec = prob.get("colspec", [])
        col_headers = [c["hdr"] for c in colspec]

        print(f"\n{BOLD}{CYAN}=== AUTOLAB SCOREBOARD: {prob.get('title', pid)} ({pid}) ==={RESET}")
        sort_desc = ", ".join(f"{c['hdr']} ({'ASC' if c.get('asc') else 'DESC'})" for c in colspec)
        print(f"{DIM}Sort Order: {sort_desc}{RESET}\n")

        hdr = f"{'RANK':<6} {'USER':<20} " + " ".join(f"{h:<14}" for h in col_headers) + f" {'SUBMITTED AT'}"
        print(f"{BOLD}{hdr}{RESET}")
        print("-" * 86)
        if not rows:
            print(f"{DIM}  (No passing submissions recorded yet for {pid}){RESET}")
        for r in rows:
            vec = r.get("scoreboard") or []
            cols_str = " ".join(f"{str(v):<14}" for v in vec)
            print(f"#{r['rank']:<5} {BOLD}{r['user']:<20}{RESET} {cols_str} {DIM}{r.get('submitted_at', '')[:19]}{RESET}")
        print()
        return 0

    # Global leaderboard
    global_rows = board.get("global_rankings", [])
    print(f"\n{BOLD}{CYAN}=== SYNTRA TUTOR — GLOBAL AUTOLAB SCOREBOARD ==={RESET}\n")
    hdr = f"{'RANK':<6} {'USER':<22} {'SOLVED':<10} {'RANK #1s':<10} {'TOTAL SCORE':<14} {'TOTAL CYCLES':<14} {'TOTAL BYTES'}"
    print(f"{BOLD}{hdr}{RESET}")
    print("-" * 92)
    if not global_rows:
        print(f"{DIM}  (No submissions recorded yet){RESET}")
    for r in global_rows:
        print(
            f"#{r['rank']:<5} {BOLD}{r['user']:<22}{RESET} "
            f"{GREEN}{r['solved_count']:<10}{RESET} "
            f"{YELLOW}{r['first_place_count']:<10}{RESET} "
            f"{r['total_score']:<14.1f} "
            f"{r['total_cycles']:<14.2f} "
            f"{r['total_bytes']} B"
        )
    print()
    return 0


def cmd_ci_grade_pr(args):
    """
    Workflow 1 (Untrusted PR Sandbox):
    1. Verifies that all changed files in the PR are strictly under `submissions/<user>/`.
    2. Grades every modified problem submission using the locked `problems/<id>/cpp/harness.cpp`.
    3. Writes verified `scoreboard_entries.json` for Workflow 2 (`workflow_run`) to consume.
    """
    user = args.user
    changed_files = [f for f in args.changed_files if f.strip()]

    from tutor.policy import verify_submission_policy
    catalog = ProblemCatalog()
    ok, violations = verify_submission_policy(changed_files, user, catalog_problems=catalog.list_problems())
    if not ok:
        for v in violations:
            print(f"{RED}✗ {v}{RESET}")
        return 1
    print(f"{GREEN}✓ PR Isolation & Policies Verified (policy/judge.rego): POL-000 through POL-005 satisfied.{RESET}")

    # Identify unique problem IDs under submissions/<user>/<problem_id>/
    prob_ids = sorted(
        {
            Path(f).parts[2]
            for f in changed_files
            if len(Path(f).parts) >= 3 and Path(f).parts[0] == "submissions" and Path(f).parts[1] == user
        }
    )

    catalog = ProblemCatalog()
    runner = TestRunner()
    entries = []
    all_passed = True

    for pid in prob_ids:
        prob = catalog.get_problem(pid)
        if not prob:
            print(f"{RED}✗ Unknown problem ID in submission: {pid}{RESET}")
            all_passed = False
            continue

        sub_dir = REPO_ROOT / "submissions" / user / prob["id"]
        langs = prob.get("languages", ["cpp"])
        sub_files = [f.name for f in sub_dir.iterdir() if f.is_file()] if sub_dir.exists() else []
        if any(f.endswith(".sh") for f in sub_files) or "sh" in langs:
            eval_lang = "sh"
        elif any(f.endswith(".rs") for f in sub_files) or "rust" in langs:
            eval_lang = "rust"
        else:
            eval_lang = langs[0] if langs else "cpp"

        print(f"⚡ Grading {user}/{prob['id']} ({eval_lang})...")
        success, log, runtime_ms, metrics = runner.run_test(prob, lang=eval_lang, submission_dir=sub_dir)
        print(log)
        if not success:
            print(f"{RED}✗ Submission failed for {prob['id']}{RESET}")
            all_passed = False
        else:
            vec = metrics["scoreboard"]
            print(f"{GREEN}✓ Passed {prob['id']}: Score={vec[0]}, Vector={vec}{RESET}")
            entries.append(
                {
                    "user": user,
                    "problem_id": prob["id"],
                    "lang": eval_lang,
                    "score": metrics["score"],
                    "scoreboard": metrics["scoreboard"],
                    "submitted_at": datetime.now(timezone.utc).isoformat(),
                    "commit_sha": args.commit_sha or "pr",
                }
            )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"user": user, "all_passed": all_passed, "entries": entries}, f, indent=2)

    return 0 if all_passed else 1


def cmd_verify_policy(args):
    """
    Enforces Syntra Tutor's canonical OPA Rego policies (`policy/architecture.rego`).
    Checks Architecture-as-Code invariants: markdown prohibition, submitter isolation,
    artifact purity, leaderboard protection, and scoring determinism.
    """
    from tutor.policy import verify_architecture_policy
    catalog = ProblemCatalog()
    problems = catalog.list_problems()

    actor = getattr(args, "actor", "") or "local-actor"
    changed_files = [f for f in getattr(args, "pr_files", []) or [] if f.strip()]
    audit_md = getattr(args, "audit_markdown", False)

    print(f"🛡️  Evaluating Syntra Tutor Architecture Policies (`policy/architecture.rego`)")
    ok, violations = verify_architecture_policy(
        changed_files=changed_files,
        actor=actor,
        catalog_problems=problems,
        check_all_markdown=audit_md,
    )
    if not ok:
        print(f"\n{RED}✗ Architecture Violations / Flagged Legacy Items ({len(violations)}):{RESET}")
        for v in violations:
            print(f"  • {RED}{v}{RESET}")
        return 1

    print(f"{GREEN}✓ All active architecture policies satisfied (ARCH-001 through ARCH-008).{RESET}")
    return 0


def cmd_ci_merge_scoreboard(args):
    """
    Workflow 2 (Trusted `workflow_run` Scoreboard Updater):
    Reads verified `scoreboard_entries.json` artifact and merges into `docs/data/leaderboard.json`.
    """
    in_path = Path(args.input)
    if not in_path.exists():
        print(f"{RED}Error: Artifact file not found: {in_path}{RESET}")
        return 1

    with open(in_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    entries = payload.get("entries", [])
    if not entries:
        print(f"{YELLOW}No passing entries to merge.{RESET}")
        return 0

    board = merge_scoreboard_entries(entries)
    print(f"{GREEN}✓ Merged {len(entries)} entry/entries into {LEADERBOARD_FILE}. Global ranked users: {len(board.get('global_rankings', []))}{RESET}")
    return 0




def cmd_sets(args):
    """Problem sets via git/plugin directory: list/add(clone)/pull/remove/archive/unarchive."""
    from tutor.sets import add_set, archive_set, list_sets, pull_sets, remove_set, unarchive_set

    action = getattr(args, "sets_action", None) or "list"
    target = getattr(args, "target", None)

    if action == "list":
        sets = list_sets()
        print(f"\n{BOLD}Problem sets ({len(sets)}):{RESET}")
        print(f"{'SET':<16} {'STATE':<10} {'PROBLEMS':<9} PATH")
        print("-" * 72)
        for s in sets:
            if s.get("archived"):
                word, colour = "archived", YELLOW
            elif s["enabled"]:
                word, colour = "enabled", GREEN
            else:
                word, colour = "disabled", DIM
            suffix = "  (git)" if s.get("git") else ""
            print(f"{s['name']:<16} {colour}{word:<10}{RESET} {s['problems']:<9} {s['path']}{suffix}")
        print()
        return 0

    if not target and action != "pull":
        print(f"{RED}Error: `tutor sets {action}` needs a set name or path.{RESET}")
        return 1

    try:
        if action == "add":
            entry = add_set(target, getattr(args, "name", None))
            print(f"{GREEN}✓ Installed problem set '{entry['name']}' ({entry['problems']} problems) at {entry['path']}.{RESET}")
            if entry["problems"] == 0:
                print(f"{YELLOW}Warning: no problems found (expected <id>/problem.json or problems/<id>/problem.json).{RESET}")
            print(f"{DIM}Update it any time with `tutor sets pull {entry['name']}`.{RESET}\n")
        elif action == "pull":
            results = pull_sets(target)
            if not results:
                print(f"{DIM}No installed problem sets to pull (install one with `tutor sets add <git-url>`).{RESET}\n")
                return 0
            failed = False
            for r in results:
                if r["skipped"]:
                    print(f"{DIM}↷ {r['name']}: skipped ({r['message']}){RESET}")
                elif r["ok"]:
                    print(f"{GREEN}✓ {r['name']}: {r['message']}{RESET}")
                else:
                    failed = True
                    print(f"{RED}✗ {r['name']}: {r['message']}{RESET}")
            print()
            return 1 if failed else 0
        elif action == "remove":
            entry = remove_set(target)
            print(f"{GREEN}✓ Removed problem set '{entry['name']}' (cloned directory deleted; re-clone with `tutor sets add` to restore).{RESET}\n")
        elif action == "archive":
            entry = archive_set(target)
            if entry.get("kind") == "system":
                print(f"{GREEN}✓ Archived system set '{entry['name']}' ({entry['problems']} problems hidden; files stay in place at {entry['path']}).{RESET}")
            else:
                print(f"{GREEN}✓ Archived problem set '{entry['name']}' ({entry['problems']} problems) -> {entry['path']}{RESET}")
            print(f"{DIM}Hidden from `tutor list`; restore any time with `tutor sets unarchive {entry['name']}`.{RESET}\n")
        elif action == "unarchive":
            entry = unarchive_set(target)
            print(f"{GREEN}✓ Unarchived problem set '{entry['name']}' ({entry['problems']} problems) -> {entry['path']} (enabled).{RESET}\n")
        else:  # pragma: no cover - argparse restricts choices
            return 1
    except ValueError as exc:
        print(f"{RED}Error: {exc}{RESET}\n")
        return 1
    return 0


def cmd_pull(args):
    sync = SyncManager()
    remote = args.remote
    print("\n🔄 Pulling latest problem sets and test harnesses...")
    success, msg = sync.pull(custom_remote=remote)
    if success:
        print(f"{GREEN}{BOLD}✓ {msg}{RESET}\n")
        return 0
    else:
        print(f"{RED}{BOLD}✗ {msg}{RESET}\n")
        return 1


def cmd_connect(args):
    sync = SyncManager()
    success, msg = sync.connect_node(args.endpoint)
    print(f"\n{GREEN}{BOLD}✓ {msg}{RESET}\n")
    return 0


def cmd_status(args):
    catalog = ProblemCatalog()
    problems = catalog.list_problems()
    config = get_config()

    total = len(problems)
    solved_count = sum(1 for p in problems if p.get("solved", False))
    unlocked_count = sum(1 for p in problems if p.get("unlocked", True) and not p.get("solved", False))

    print(f"\n{BOLD}{CYAN}=== SYNTRA TUTOR STATUS ==={RESET}\n")
    print(f"  • Workspace : {config.get('workspace_dir')}")
    print(f"  • Upstream  : {config.get('remote_url')}")
    print(f"  • Node      : {config.get('distributed_node') or '(Local standalone + GitHub Pages Scoreboard)'}")
    print(f"  • Solved    : {GREEN}{solved_count} / {total} problems{RESET}")
    print(f"  • Unlocked  : {CYAN}{unlocked_count} ready to solve{RESET}\n")
    return 0


def cmd_slice(args):
    """Clean-room contract slicer powered by lgcc: strips function bodies to stubs while preserving signatures."""
    target_path = Path(args.file)
    if not target_path.exists():
        print(f"{RED}Error: File '{args.file}' not found.{RESET}")
        return 1

    bin_path = LGCC_BIN if LGCC_BIN.exists() else Path(shutil.which("lgcc") or "")
    if bin_path.exists():
        proc = subprocess.run([str(bin_path), "--skeletonize", str(target_path)], capture_output=True, text=True)
        if proc.returncode == 0:
            output = proc.stdout
        else:
            print(f"{RED}lgcc error:\n{proc.stderr}{RESET}")
            return 1
    else:
        print(f"{YELLOW}Warning: lgcc binary not found. Build via 'cargo build --release' in crates/lgcc.{RESET}")
        return 1

    if args.output:
        with open(args.output, "w") as f:
            f.write(output)
        print(f"{GREEN}✓ Wrote problem stub to {args.output}{RESET}")
    else:
        print(output)
    return 0


def cmd_lint(args):
    """Formal task linter & contract verifier powered by lgcc."""
    root = args.root or "."
    bin_path = LGCC_BIN if LGCC_BIN.exists() else Path(shutil.which("lgcc") or "")
    if bin_path.exists():
        proc = subprocess.run([str(bin_path), "--lint-tasks", root], capture_output=False)
        return proc.returncode
    else:
        print(f"{YELLOW}Warning: lgcc binary not found. Build via 'cargo build --release' in crates/lgcc.{RESET}")
        return 1


def cmd_identity(args):
    """Manage sovereign learner identity and profile persistence (Issue #7)."""
    from tutor.identity import (
        get_or_create_profile,
        set_handle,
        set_preferences,
        export_profile,
        import_profile,
        purge_profile,
        PROFILE_FILE,
    )

    if args.purge:
        purge_profile()
        print(f"{GREEN}✓ Sovereign identity and local profile purged successfully.{RESET}")
        return 0

    if args.import_file:
        imported = import_profile(Path(args.import_file))
        print(f"{GREEN}✓ Imported profile for @{imported.get('handle')}{RESET}")
        print(f"  • DID: {CYAN}{imported.get('did')}{RESET}")
        return 0

    if args.export_file:
        out = export_profile(Path(args.export_file))
        print(f"{GREEN}✓ Exported profile to {out}{RESET}")
        return 0

    if args.set_handle:
        profile = set_handle(args.set_handle)
        print(f"{GREEN}✓ Handle updated to @{profile['handle']}{RESET}")
        return 0

    if args.track or args.diff:
        profile = set_preferences(target_track=args.track, target_difficulty=args.diff)
        print(f"{GREEN}✓ Preferences updated.{RESET}")
        return 0

    profile = get_or_create_profile()
    print(f"\n{BOLD}{CYAN}=== Syntra Tutor Sovereign Learner Profile (Issue #7) ==={RESET}")
    print(f"  • {BOLD}Handle{RESET}         : @{profile.get('handle', 'anonymous')}")
    print(f"  • {BOLD}DID Identifier{RESET} : {profile.get('did', 'none')}")
    print(f"  • {BOLD}Profile File{RESET}   : {PROFILE_FILE}")
    print(f"  • {BOLD}Created At{RESET}     : {profile.get('created_at', 'unknown')}")
    solved_count = len(profile.get("progress", {}).get("solved", []))
    print(f"  • {BOLD}Solved Count{RESET}   : {GREEN}{solved_count}{RESET} / 78 problems")
    pref = profile.get("preferences", {})
    print(f"  • {BOLD}Target Track{RESET}   : {pref.get('target_track') or 'All Tracks'}")
    print(f"  • {BOLD}Difficulty{RESET}     : {pref.get('target_difficulty') or 'all'}\n")
    return 0


def _validate_targets(targets, quiet_ok: bool = False, strict: bool = False):
    """Compiler-like check shared by `tutor validate`/`check`, `tutor watch`, `tutor new`.

    Author fills the scaffolded fields; this reports every diagnostic it
    finds (never stops at the first): *errors* for missing/incorrect fields
    (schema violations, id/dir mismatch, unknown prerequisites, missing
    language dirs/harness) and *warnings* for incomplete work (TODO
    placeholders, assertion-free harness, empty tags). With ``strict``
    (the `-Werror` analog) warnings count as errors.

    Returns (total_errors, checked_count).
    """
    from tutor.template import validate_meta

    known_ids = {p["id"] for p in ProblemCatalog().list_problems()}
    total_errors = 0
    total_warnings = 0
    for prob_dir in targets:
        meta_file = prob_dir / "problem.json"
        try:
            meta = json.loads(meta_file.read_text())
        except Exception as e:
            print(f"{RED}✗ {prob_dir.name}: unreadable problem.json ({e}){RESET}")
            total_errors += 1
            continue

        errors = validate_meta(meta)
        warnings = []

        spec = load_problem_spec(prob_dir, meta)
        if not spec.strip():
            errors.append("missing problem statement: expected README.md/spec.md beside problem.json (or legacy embedded 'spec')")
        elif "TODO" in spec:
            warnings.append("problem statement still contains TODO placeholder(s) — fill in README.md/spec.md")

        pid = meta.get("id", "")
        if pid and pid != prob_dir.name:
            errors.append(f"id {pid!r} does not match directory name {prob_dir.name!r}")

        # Cross-check: depends_on must reference existing, other problems
        deps = meta.get("depends_on") if isinstance(meta.get("depends_on"), list) else []
        for dep in deps:
            if dep == pid:
                errors.append("depends_on includes the problem itself")
            elif dep not in known_ids:
                errors.append(f"depends_on references unknown problem id {dep!r}")

        for lang in meta.get("languages") or []:
            lang_dir = prob_dir / lang
            if not lang_dir.is_dir():
                errors.append(f"language directory {lang!r} missing")
            elif lang == "cpp":
                harness = lang_dir / "harness.cpp"
                if not harness.exists():
                    errors.append("cpp/harness.cpp missing (locked judge)")
                else:
                    htext = harness.read_text(encoding="utf-8", errors="ignore")
                    if "TODO" in htext:
                        warnings.append("cpp/harness.cpp still contains TODO placeholder(s) — add real assertions")
                    elif "assert(" not in htext:
                        warnings.append("cpp/harness.cpp contains no assertions")

        if not meta.get("tags"):
            warnings.append("tags is empty (optional, but helps discovery)")

        if errors:
            total_errors += len(errors)
            print(f"{RED}✗ {prob_dir.name}:{RESET}")
            for err in errors:
                print(f"    - {err}")
        if warnings:
            total_warnings += len(warnings)
            print(f"{YELLOW}⚠ {prob_dir.name}:{RESET}")
            for warn in warnings:
                print(f"    - {warn}")
        if not errors and not warnings and not quiet_ok:
            print(f"{GREEN}✓ {prob_dir.name}{RESET}")
    if strict:
        total_errors += total_warnings
    return total_errors, len(targets)


def cmd_new(args):
    """Scaffold a new problem from the canonical template (issue #36)."""
    from tutor.template import (
        PROBLEMS_DIR,
        normalize_problem_id,
        scaffold_problem,
    )

    # Non-interactive scaffold (cargo-new style): `tutor new` writes the
    # skeleton files with defaults; the author fills the fields in an
    # editor and runs `tutor validate`/`check` like a compiler pass.
    # No stdin prompts — scriptable, testable, works for external sets.
    raw = args.problem_id or args.slug
    if not raw:
        print(f"{RED}Error: `tutor new` needs a slug or id, e.g. `tutor new lockfree-stack` (see `tutor new --help`).{RESET}")
        return 2
    title = args.title

    # Target set: --dir wins, then --set (by name/path, see `tutor sets`),
    # else the builtin problems/ tree.
    if getattr(args, "dir", None):
        problems_dir = Path(args.dir).expanduser()
    elif getattr(args, "set", None):
        from tutor.sets import resolve_set

        entry = resolve_set(args.set)
        if entry is None:
            print(f"{RED}Error: unknown problem set {args.set!r} (see `tutor sets list`).{RESET}")
            return 1
        problems_dir = Path(entry["path"])
    else:
        problems_dir = PROBLEMS_DIR

    try:
        problem_id = normalize_problem_id(raw, problems_dir)
    except ValueError as e:
        print(f"{RED}Error: {e}{RESET}")
        return 1

    title = title or problem_id.split("-", 1)[-1].replace("-", " ").title()

    try:
        prob_dir = scaffold_problem(
            problem_id,
            title,
            difficulty=args.difficulty,
            category=args.category,
            track=args.track,
            tags=args.tags,
            depends_on=args.depends_on,
            problems_dir=problems_dir,
        )
    except (ValueError, FileExistsError) as e:
        print(f"{RED}Error: {e}{RESET}")
        return 1

    # Validate immediately so authors never start from a broken scaffold,
    # and force the SQLite index to pick up the new problem right away.
    errors, _ = _validate_targets([prob_dir], quiet_ok=True)

    try:
        display_dir = str(prob_dir.relative_to(REPO_ROOT))
    except ValueError:
        display_dir = str(prob_dir)

    print(f"\n{GREEN}✓ Created {BOLD}{problem_id}{RESET}  ({args.difficulty}, {errors} error(s) — diagnostics above)")
    print(f"  • {display_dir}/")
    print(f"      README.md              ← problem statement/spec (fill me in)")
    print(f"      problem.json           ← typed metadata (fill me in)")
    print(f"      cpp/solution_stub.hpp  ← API skeleton students receive")
    print(f"      cpp/solution.hpp       ← compiles green out of the box")
    print(f"      cpp/harness.cpp        ← locked judge — add assertions")
    print(f"      cpp/Makefile           ← make test compiles & runs the harness")
    if errors:
        print(f"\n{RED}Fix the diagnostics above before committing.{RESET}")
        return 1
    print(f"\n  Next: fill in the fields (README.md spec, problem.json metadata,")
    print(f"        stub API, harness assertions), then check like a compiler:")
    print(f"        {DIM}tutor validate {problem_id}                    # missing/incorrect-field diagnostics{RESET}")
    print(f"        {DIM}make -C {display_dir}/cpp test   # compile+run harness{RESET}")
    print(f"        {DIM}tutor watch --dir {display_dir}        # re-check on every save{RESET}")
    if getattr(args, "editor", False):
        editor = resolve_editor()
        print(f"\n{DIM}Opening {editor} {prob_dir / 'README.md'}...{RESET}\n")
        subprocess.call([*shlex.split(editor), str(prob_dir / "README.md")])
    return 0


def cmd_validate(args):
    """Check problem fields like a compiler pass (issue #36): `tutor validate`/`check`."""
    from tutor.template import PROBLEMS_DIR

    if args.problem_id:
        direct = Path(args.problem_id).expanduser()
        if direct.is_dir() and (direct / "problem.json").exists():
            targets = [direct]
        else:
            catalog = ProblemCatalog()
            problem = catalog.get_problem(args.problem_id)
            if not problem:
                print(f"{RED}Error: Problem '{args.problem_id}' not found.{RESET}")
                return 1
            targets = [Path(problem["dir"])]
    else:
        targets = sorted(Path(p["dir"]) for p in ProblemCatalog().list_problems())
        if not targets:
            targets = sorted(
                d for d in PROBLEMS_DIR.iterdir()
                if d.is_dir() and (d / "problem.json").exists()
            )

    total_errors, count = _validate_targets(targets, strict=bool(getattr(args, "strict", False)))
    if total_errors:
        print(f"\n{RED}{total_errors} validation error(s) across {count} problem(s).{RESET}")
        return 1
    print(f"\n{GREEN}All {count} problem(s) valid.{RESET}")
    return 0


def cmd_watch(args):
    """Live-validate the problems tree on file changes (author workflow)."""
    from tutor.template import PROBLEMS_DIR, Watcher

    watch_dir = Path(args.dir).resolve() if getattr(args, "dir", None) else PROBLEMS_DIR
    if not watch_dir.exists():
        print(f"{RED}Error: {watch_dir} does not exist.{RESET}")
        return 1

    watcher = Watcher([watch_dir], interval=0.4)
    watcher.poll()  # seed baseline

    def run_check():
        targets = sorted(
            d for d in watch_dir.iterdir()
            if d.is_dir() and (d / "problem.json").exists()
        )
        os.system("clear")
        print(f"{BOLD}{CYAN}tutor watch — {watch_dir} (Ctrl-C to stop){RESET}\n")
        errors, count = _validate_targets(targets, quiet_ok=True)
        bad = []
        for prob_dir in targets:
            try:
                meta = json.loads((prob_dir / "problem.json").read_text())
            except Exception:
                bad.append(prob_dir.name)
                continue
            from tutor.template import validate_meta
            if validate_meta(meta):
                bad.append(prob_dir.name)
        if errors:
            print(f"\n{RED}{errors} issue(s) in {len(bad)} problem(s): {', '.join(bad)}{RESET}")
        else:
            print(f"\n{GREEN}✓ All {count} problem(s) valid.{RESET}")

    run_check()
    print(f"\n{DIM}Watching for changes…{RESET}")
    try:
        while True:
            changed = watcher.wait_for_change()
            run_check()
            names = ", ".join(sorted(Path(c).name for c in changed)[:5])
            print(f"{DIM}↻ triggered by: {names}{RESET}")
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Stopped watching.{RESET}")
    return 0



# --- syntra self-hosted CLI patch ---
def _print_learner_help(topic=None):
    """Practice loop + authoring. Grading is local (your machine is the server)."""
    if topic:
        return main([topic, "-h"])
    print(f"""{BOLD}{CYAN}Syntra Tutor{RESET} — systems problems, graded on your machine.

{BOLD}Practice{RESET}
  tutor list [--track NAME]    browse problems
  tutor pick <id>              scaffold + open editor
  tutor test [id]              run locked harness locally
  tutor submit [id]            stage a passing solution
  tutor scoreboard             rankings (local / host ledger)
  tutor status                 progress
  tutor pull                   refresh problem sets
  tutor dag                    prerequisite tree
  tutor next                    suggest next problem
  tutor path                    view/edit learning path
  tutor identity               handle / preferences

{BOLD}Authoring{RESET}
  tutor new <slug>             scaffold a new problem
  tutor validate [id]          check problem.json
  tutor watch                  live-validate on save

{BOLD}Host grading{RESET}
  # grade someone else's tree without checking out a PR:
  tutor test <id> --submission-dir /path/to/their/solution

{BOLD}Also{RESET}
  tutor help <cmd>             detailed help for one command
  tutor -h                     full argparse listing

Ids accept short or long forms. Omit id on test/submit to use the workspace.
""")
    return 0


def main(argv=None):

    raw = list(argv) if argv is not None else sys.argv[1:]
    if raw and raw[0] in ("help", "h"):
        return _print_learner_help(raw[1] if len(raw) > 1 else None)

    # Bare `tutor <problem_id>` shows full problem details (list truncates titles).
    _KNOWN_COMMANDS = {
        "help", "h", "list", "ls", "dag", "tree", "next", "path", "pick", "test",
        "submit", "scoreboard", "board", "pull", "sync", "status", "identity",
        "id", "profile", "new", "create", "validate", "check", "watch", "sets", "show",
    }
    if raw and raw[0] not in _KNOWN_COMMANDS and not raw[0].startswith("-"):
        return _show_problem(raw[0])

    parser = argparse.ArgumentParser(
        prog="tutor",
        description=(
            "Syntra Tutor — practice systems problems. "
            "Graded locally (your machine is the server). "
            "Core: list → pick → test → submit → scoreboard."
        ),
        epilog=(
            "tutor help  — short overview. "
            "Grade a received submission: "
            "tutor test <id> --submission-dir /path/to/solution"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--version", action="version", version=f"tutor {__version__}")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    p_help = subparsers.add_parser(
        "help", aliases=["h"],
        help="Short overview (practice + authoring + host grading)",
    )
    p_help.add_argument(
        "topic", nargs="?", default=None,
        help="Optional command for detailed help",
    )
    p_help.set_defaults(func=lambda a: _print_learner_help(getattr(a, "topic", None)))



    # list
    p_list = subparsers.add_parser("list", aliases=["ls"], help="List available problem sets and DAG unlock status")
    p_list.add_argument("--track", default=None, help="Filter by track name or number")
    p_list.add_argument("--unlocked", action="store_true", help="Show only unlocked problems")
    p_list.set_defaults(func=cmd_list)

    # show (also reachable as bare `tutor <problem_id>`)
    p_show = subparsers.add_parser("show", help="Show full details (untruncated title/spec) for a problem")
    p_show.add_argument("problem_id", help="Problem id or shorthand, e.g. 'tt023' or '023'")
    p_show.set_defaults(func=cmd_show)

    # dag / tree
    p_dag = subparsers.add_parser("dag", aliases=["tree"], help="Visualize the Prerequisite Skill-Tree DAG")
    p_dag.set_defaults(func=cmd_dag)

    # adaptive learning path
    p_next = subparsers.add_parser("next", help="Suggest the next problem to work on")
    p_next.set_defaults(func=cmd_learning_next)
    p_path = subparsers.add_parser("path", help="View and edit your personal learning path")
    p_path.add_argument("--set", dest="set_ids", nargs="*", default=None, metavar="ID")
    p_path.add_argument("--add", dest="add_id", metavar="ID")
    p_path.add_argument("--remove", dest="remove_id", metavar="ID")
    p_path.set_defaults(func=cmd_learning_path)
    # pick
    p_pick = subparsers.add_parser("pick", help="Scaffold and open a problem solution in editor")
    p_pick.add_argument("problem_id", help="Problem ID (e.g. 002, 2, or 002-hypervector-hamming)")
    p_pick.add_argument("--lang", default=None, help="Implementation language (cpp, rust, python)")
    p_pick.add_argument("--no-edit", action="store_true", help="Do not launch editor automatically")
    p_pick.add_argument("--force", action="store_true", help="Bypass prerequisite lock check")
    p_pick.set_defaults(func=cmd_pick)

    # test
    p_test = subparsers.add_parser("test", help="Execute locked test harness and compute Autolab scoreboard metrics")
    p_test.add_argument("--remote", choices=("godbolt",), default=None,
                       help="Compile+run via Compiler Explorer (godbolt)")
    p_test.add_argument("problem_id", nargs="?", default=None, help="Problem ID (optional if inside workspace)")
    p_test.add_argument("--lang", default=None, help="Implementation language")
    p_test.add_argument("--submission-dir", default=None, help="Explicit directory containing solution to grade")
    p_test.set_defaults(func=cmd_test)

    # submit
    p_sub = subparsers.add_parser("submit", help="Verify and stage solution into submissions/<user>/<id>/ for PR")
    p_sub.add_argument("problem_id", nargs="?", default=None, help="Problem ID")
    p_sub.add_argument("--user", default=None, help="GitHub username for scoreboard attribution")
    p_sub.add_argument("--lang", default=None, help="Implementation language")
    p_sub.add_argument("--update-board", action="store_true", help="Also merge directly into local leaderboard.json")
    p_sub.set_defaults(func=cmd_submit)

    # scoreboard
    p_board = subparsers.add_parser("scoreboard", aliases=["board"], help="Display Autolab Scoreboard rankings")
    p_board.add_argument("-p", "--problem", default=None, help="Show multi-metric scoreboard for a specific problem")
    p_board.set_defaults(func=cmd_scoreboard)



    # pull
    p_pull = subparsers.add_parser("pull", aliases=["sync"], help="Pull updated problem sets & tests from remote")
    p_pull.add_argument("remote", nargs="?", default=None, help="Optional remote repository URL")
    p_pull.set_defaults(func=cmd_pull)





    # status
    p_stat = subparsers.add_parser("status", help="Show workspace status and solved metrics")
    p_stat.set_defaults(func=cmd_status)

    # identity / profile
    p_id = subparsers.add_parser("identity", aliases=["id", "profile"], help="Manage sovereign learner identity and profile persistence (Issue #7)")
    p_id.add_argument("--set-handle", default=None, help="Update learner display handle")
    p_id.add_argument("--track", default=None, help="Update preferred learning track (e.g. 'Track 0')")
    p_id.add_argument("--diff", default=None, choices=["all", "Easy", "Medium", "Hard"], help="Update target difficulty")
    p_id.add_argument("--export-file", default=None, help="Export profile JSON backup to file path")
    p_id.add_argument("--import-file", default=None, help="Import profile JSON backup from file path")
    p_id.add_argument("--purge", action="store_true", help="Verified deletion: purge local sovereign identity and profile")
    p_id.set_defaults(func=cmd_identity)

    # new (issue #36: problem templates)
    p_new = subparsers.add_parser(
        "new", aliases=["create"],
        help="Scaffold a new problem: `tutor new lockfree-stack` (id auto-numbered)",
    )
    p_new.add_argument("problem_id", nargs="?", default=None,
                       help="Slug or full id, e.g. 'lockfree-stack' or '079-lockfree-stack' or 'tt029-two-sum'. "
                            "Bare slugs get the next prefix automatically (numbering style follows the target set). "
                            "Required — creation is non-interactive: fill the scaffolded files, then `tutor validate`.")
    p_new.add_argument("--title", required=False, default=None, help="Human-readable problem title")
    p_new.add_argument("--slug", default=None, help="Alias for the positional slug (deprecated)")
    p_new.add_argument("--difficulty", default="Medium", choices=["Easy", "Medium", "Hard"])
    p_new.add_argument("--category", default="", help="Skill category (also used as track if --track omitted)")
    p_new.add_argument("--track", default="", help="Curriculum track grouping")
    p_new.add_argument("--tags", nargs="*", default=[], help="Free-form keyword tags")
    p_new.add_argument("--depends-on", nargs="*", default=[], help="Prerequisite problem ids")
    p_new.add_argument("--set", default=None, help="Problem set to create in, by name or path (see `tutor sets list`); default: builtin")
    p_new.add_argument("--dir", default=None, help="Problem root directory to create in (overrides --set)")
    p_new.add_argument("--editor", action="store_true", help="Open README.md in $EDITOR after scaffolding")
    p_new.set_defaults(func=cmd_new)

    # validate/check (issue #36: compiler-like diagnostics for problem fields)
    p_val = subparsers.add_parser(
        "validate", aliases=["check"],
        help="Check problems like a compiler: report missing/incorrect fields (alias: check)",
    )
    p_val.add_argument("problem_id", nargs="?", default=None,
                       help="Check a single problem id or problem directory (default: all visible problems)")
    p_val.add_argument("--strict", action="store_true",
                       help="Treat incomplete (TODO) warnings as errors, like -Werror")
    p_val.set_defaults(func=cmd_validate)

    # watch (author workflow: live re-validation on save)
    p_watch = subparsers.add_parser(
        "watch",
        help="Live-validate problems/ on every file save (Ctrl-C to stop)",
    )
    p_watch.add_argument("--dir", default=None, help="Directory to watch (default: problems/)")
    p_watch.set_defaults(func=cmd_watch)

    # sets (git/plugin-directory model: clone/pull/remove/rename under problem_sets/)
    p_sets = subparsers.add_parser(
        "sets",
        help="Manage problem sets (list/add=git clone/pull/remove/archive/unarchive)",
    )
    p_sets.add_argument(
        "sets_action", nargs="?", default="list",
        choices=["list", "add", "remove", "pull", "archive", "unarchive"],
        help="Action to perform (default: list)",
    )
    p_sets.add_argument(
        "target", nargs="?", default=None,
        help="Set name (for `add`: git URL or local path; for `pull`: optional set name)",
    )
    p_sets.add_argument(
        "name", nargs="?", default=None,
        help="With `add`: installation directory name under problem_sets/ (default: derived from source)",
    )
    p_sets.add_argument(
        "--delete", action="store_true",
        help="Accepted for compatibility; `remove` always deletes the cloned directory",
    )
    p_sets.set_defaults(func=cmd_sets)

    args = parser.parse_args(argv)
    if not args.command:
        return cmd_list(args)

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
