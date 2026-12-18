# Creating and Managing Problems

Tutor problem creation works like a compiler, not a wizard:

1. `tutor new` writes a **skeleton** (like an empty source file).
2. You **fill in the fields** in your editor: `problem.json`, `README.md`,
   the C++ stub, and the harness assertions.
3. `tutor validate` (alias `tutor check`) is the **compiler pass**: it reads
   your fields and reports every missing or incorrect one as a diagnostic.
4. `tutor test` **runs the judge** against a student submission.

Everything below is one worked example you can copy-paste: a new "two-sum"
problem in an external problem set. Commands assume `tutor` is on your
`PATH` (see `make install` in the repo root).

---

## 1. Scaffold the skeleton

```bash
tutor new --set practice two-sum \
  --title "Two Sum Indices" --difficulty Easy \
  --tags arrays hash-map
```

Output (note the warnings — they are the checker telling you what is left
to fill in, exactly like compiler warnings on a fresh file):

```
⚠ tt029-two-sum:
    - problem statement still contains TODO placeholder(s) — fill in README.md/spec.md
    - cpp/harness.cpp still contains TODO placeholder(s) — add real assertions

✓ Created tt029-two-sum  (Easy, 0 error(s) — diagnostics above)
```

What happened:

- `two-sum` is a bare slug, so `tutor new` auto-numbered it by scanning the
  target set: the `practice` set's highest id is `tt028`, so you get
  `tt029`. Numbering is **per set** — in the builtin set the same slug
  would become the next bare `NNN-…` id.
- `--set practice` resolved through `tutor sets` to
  `~/.local/share/tutor/problem_sets/practice/`. Without `--set`/`--dir`
  the scaffold lands in the builtin `problems/` tree in this repo.
- Flags pre-fill fields (`--title`, `--difficulty`, `--tags`); anything you
  omit gets a default you correct later in `problem.json`. Add `--editor`
  to open `README.md` in `$EDITOR` immediately.

You now have:

```
tt029-two-sum/
├── README.md              ← prose spec (source of truth for text)
├── problem.json           ← typed metadata (9 fields, see §2)
└── cpp/
    ├── Makefile           ← `make test` compiles+runs the harness
    ├── harness.cpp        ← locked judge — write assertions here
    ├── solution.hpp       ← your reference solution (test against this)
    └── solution_stub.hpp  ← what students receive (API skeleton)
```

## 2. Fill the fields

### `problem.json` — typed metadata only

Prose never goes in JSON. `problem.json` carries exactly nine typed fields:

```json
{
  "id": "tt029-two-sum",
  "title": "Two Sum Indices",
  "track": "Practice",
  "category": "Practice",
  "difficulty": "Easy",
  "depends_on": [],
  "tags": ["arrays", "hash-map"],
  "colspec": [
    {"hdr": "Score", "asc": false},
    {"hdr": "Cycles/Op", "asc": true},
    {"hdr": "Bytes", "asc": true}
  ],
  "languages": ["cpp"]
}
```

| Field | Meaning | Checked by `tutor validate` |
|---|---|---|
| `id` | Directory name; unique across **all visible sets** | format `[tt]NNN-slug`; must equal the directory name |
| `title` | One-line human title shown in `tutor list` | non-empty |
| `track` | Coarse grouping in list output | non-empty |
| `category` | Skill category (recommendations/stats) | non-empty |
| `difficulty` | `Easy` \| `Medium` \| `Hard` | must be one of the three |
| `depends_on` | Prerequisite problem ids (DAG edges) | must exist; must not include itself |
| `tags` | Free-form keywords | warning if empty (not an error) |
| `colspec` | Leaderboard columns: `hdr` + sort direction | each entry needs `hdr` and `asc` |
| `languages` | Language dirs to build, e.g. `["cpp"]` | each `languages/<dir>` must exist |

### `README.md` — the prose spec (replace the TODO template)

```markdown
# tt029: Two Sum Indices

## Problem Statement

Given an array `nums` and an integer `target`, return the indices of the
two distinct elements that add up to `target`.

- Exactly one solution exists; the same element may not be used twice.
- Return the pair in ascending index order (`i < j`).
- If no pair sums to `target`, return an empty vector.

## API

    std::vector<int> two_sum(const std::vector<int>& nums, int target);

## Examples

- `two_sum({2, 7, 11, 15}, 9)` → `{0, 1}`
- `two_sum({3, 2, 4}, 6)` → `{1, 2}`
- `two_sum({3, 3}, 6)` → `{0, 1}`

## Constraints

- Correctness on the cases above plus empty/singleton inputs.
- Expected O(n) time (hash map); O(n²) passes correctness but is not the
  intended solution.
```

### `cpp/solution_stub.hpp` — the student-facing API

Students get this file (copied to `solution.hpp` in their workspace), so
declare the exact signatures from the spec and nothing more:

```cpp
#pragma once
#include <vector>

inline std::vector<int> two_sum(const std::vector<int>& nums, int target) {
    // TODO: return the ascending indices i < j with nums[i] + nums[j] == target,
    //       or {} if there is no such pair.
    (void)nums; (void)target;
    return {};
}
```

### `cpp/harness.cpp` — the locked judge

Assertions only; the runner wraps `main` itself, so do **not** print any
sentinel lines. Mirror the spec's cases:

```cpp
// LOCKED — do not modify. Judges tt029-two-sum.
#include "solution.hpp"

#include <cassert>
#include <iostream>
#include <vector>

int main() {
    std::cout << "=== Running tt029-two-sum Test Suite ===\n";

    assert(two_sum({2, 7, 11, 15}, 9) == std::vector<int>({0, 1}));
    std::cout << "  - basic pair ... [PASS]\n";

    assert(two_sum({3, 2, 4}, 6) == std::vector<int>({1, 2}));
    assert(two_sum({3, 3}, 6) == std::vector<int>({0, 1}));
    std::cout << "  - duplicates / later pair ... [PASS]\n";

    assert(two_sum({}, 9).empty());
    assert(two_sum({5}, 9).empty());
    assert(two_sum({1, 2, 3}, 99).empty());
    std::cout << "  - no-solution cases ... [PASS]\n";

    std::cout << "ALL TESTS PASSED" << std::endl;
    return 0;
}
```

### `cpp/solution.hpp` — your reference solution

Write the intended solution here so `make test` goes green while you
author. (Builtin problems ship without this file once verified — students
only ever receive the stub — but keeping it during development is the
fastest loop.)

```cpp
#pragma once
#include <unordered_map>
#include <vector>

inline std::vector<int> two_sum(const std::vector<int>& nums, int target) {
    std::unordered_map<int, int> seen;
    for (int i = 0; i < (int)nums.size(); ++i) {
        auto it = seen.find(target - nums[i]);
        if (it != seen.end()) return {it->second, i};
        seen[nums[i]] = i;
    }
    return {};
}
```

## 3. Check like a compiler

```bash
make -C ~/.local/share/tutor/problem_sets/practice/tt029-two-sum/cpp test
tutor validate tt029-two-sum
tutor check --strict tt029-two-sum   # TODO warnings become errors (-Werror)
tutor watch --dir ~/.local/share/tutor/problem_sets/practice   # re-check on save
```

Diagnostics come in two severities:

- **Errors** (exit 1): missing/incorrect fields — schema violations, an
  `id` that doesn't match its directory, unknown `depends_on`, a missing
  language directory or `cpp/harness.cpp`, a missing problem statement.
- **Warnings** (exit 0): incomplete work — `TODO` placeholders left in the
  spec or harness, a harness with no assertions, empty `tags`.

Example: break three fields and run the checker — it reports *all* of them
in one pass, like a compiler, instead of stopping at the first:

```
$ tutor validate tt029-two-sum
✗ tt029-two-sum:
    - difficulty 'Impossible' must be one of ['Easy', 'Medium', 'Hard']
    - id 'tt999-two-sum' does not match directory name 'tt029-two-sum'
    - depends_on references unknown problem id 'nope-missing'
3 validation error(s) across 1 problem(s).
```

Validate targets, from narrowest to broadest:

```bash
tutor validate tt029-two-sum                                  # by id (any visible set)
tutor validate ~/.local/share/tutor/problem_sets/practice/tt029-two-sum  # by directory (even hidden sets)
tutor validate                                                # every visible problem in every visible set
```

For live feedback while editing, `tutor watch --dir <problems-root>`
re-runs the same diagnostics on every save.

## 4. Smoke-test as a student, then commit

```bash
tutor pick tt029-two-sum   # scaffolds a workspace from the stub, opens $EDITOR
# (the stub returns {} — submit to prove the judge actually bites)
tutor test tt029-two-sum   # must FAIL against the untouched stub
# …implement the solution in the workspace…
tutor test tt029-two-sum   # must pass

# ship it: the set is a git repo, so commit inside it
git -C ~/.local/share/tutor/problem_sets/practice add tt029-two-sum
git -C ~/.local/share/tutor/problem_sets/practice commit -m "Add tt029 two-sum"
```

For a builtin problem, commit the new directory in this repo instead
(`problems/tt029-…` → `problems/0NN-<slug>/` numbering applies there).

If the stub passes your harness, your assertions are too weak — fix the
harness before committing, not after students find it.

---

## Managing problem sets

A **problem set** is just a git repository cloned into
`~/.local/share/tutor/problem_sets/<name>/`. Tutor adds no registry and no
database of its own: **presence is visibility**. A set in that directory is
visible to `tutor list/pick/test`; a set that isn't there (or is renamed
under `.archive/`) is not. All lifecycle operations are therefore `git`
plus the filesystem — versioning, rollback, and updates come from git.

Two system sets are exceptions, never installed or deleted via `sets`:

- **builtin** — `~/Code/tutor/problems/`, versioned with this repo.
  Update with `git pull` in the tutor repo.
- **user** — `~/.local/share/tutor/problems/`, a mirror rebuilt by
  `tutor pull` from the remote. Anything you put there is wiped on the
  next pull — never author in it.

### Inspect

```
$ tutor sets list
SET              STATE      PROBLEMS  PATH
------------------------------------------------------------------------
builtin          archived   79        /home/yassine/Code/tutor/problems
user             enabled    0         /home/yassine/.local/share/tutor/problems
practice         enabled    24        /home/yassine/.local/share/tutor/problem_sets/practice  (git)
```

`(git)` marks clones that `tutor sets pull` can update.

### Install, update, hide, remove

```bash
# Install: git clone (URL, or local path — copied/cloned into problem_sets/)
tutor sets add https://github.com/example/problems.git            # name derived from repo
tutor sets add ~/Code/my-problems my-set                           # explicit install name

# Update every cloned set, or one set: git pull --ff-only inside the clone
tutor sets pull
tutor sets pull my-set

# Hide reversibly: rename the clone under problem_sets/.archive/ (files kept)
tutor sets archive my-set
tutor sets unarchive my-set

# Remove: delete the clone directory (re-clone to restore — git is the backup)
tutor sets remove my-set
```

Pinning and rollback are plain git in the clone:
`git -C ~/.local/share/tutor/problem_sets/my-set checkout v1.2`, then
`tutor sets pull` fast-forwards again. If `pull` reports a divergence,
resolve it inside the clone with normal git commands; Tutor never merges
for you. `rm -rf ~/.local/share/tutor/problem_sets/<name>` by hand is
always equivalent to `tutor sets remove`.

System sets can be hidden but never moved or deleted:
`tutor sets archive builtin` hides the builtin catalog (files untouched)
and `tutor sets unarchive builtin` restores it — you can verify with
`tutor sets list`.

### Set layout

A set repo may lay problems out either flat or under a `problems/`
subdirectory (the builtin repo layout); Tutor detects both:

```
<set>/<id>/problem.json            flat
<set>/problems/<id>/problem.json   nested (tutor-repo style)
```

### Generating a set from another source of truth

If your problems already live as files elsewhere (e.g. kata
`<N>d.md` + `<N>s.hpp` + `<N>t.cpp`), don't hand-write Tutor problems —
write a small generator that emits `problem.json` + `README.md` + stub +
harness into the set repo, commit the generated output there, and let
`tutor sets pull` track it. `~/Code/practice/export_to_tutor.py` is a
worked example of exactly this pattern.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `depends_on references unknown problem id` | typo, or the prerequisite is in a hidden set | fix the id; `tutor sets unarchive <set>` if the prereq lives there |
| `id … does not match directory name` | renamed directory or edited `id` | make the two identical |
| `missing problem statement` | no `README.md`/`spec.md` beside `problem.json` | add one; prose belongs in Markdown, never in JSON |
| `--strict` fails on a fresh scaffold | TODO placeholders are warnings by design | fill the fields; `--strict` is your "done means done" gate |
| `tutor new` → `already exists` | id collision in the target set | pick another slug or delete the old directory |
| Problem not in `tutor list` | set hidden/absent, or id duplicated by another visible set | `tutor sets list`; ids must be unique across visible sets (prefix your set, e.g. `tt`) |
| Stub passes the harness | assertions too weak | add cases (edges, duplicates, empty) until the stub fails |
| `tutor sets pull` skips a set | plain directory copy, or no git remote | `git -C <clone> remote add origin <url>` |
| `tutor pull` wiped my problems | you authored in the `user` set mirror | move/author in a cloned set under `problem_sets/` instead |

## Author checklist

1. `tutor new <slug> [--set <name>]` — skeleton with defaults.
2. Fill `problem.json` (9 typed fields), `README.md` (spec), stub API,
   harness assertions, reference `solution.hpp`.
3. `make -C <problem>/cpp test` — harness green against your reference.
4. `tutor validate <id>` — zero errors; `tutor check --strict <id>` —
   zero TODO warnings.
5. `tutor pick <id>` + `tutor test <id>` — stub fails, solution passes.
6. Commit the problem directory inside its set repo.
