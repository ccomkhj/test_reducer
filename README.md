<h1 align="center">✂️ test-reducer</h1>

<p align="center">
  <b>Your coding agent wrote 400 tests. You need 60.</b><br>
  Mutation testing finds the tests that actually catch bugs. test-reducer keeps those and deletes the rest.
</p>

<p align="center">
  <a href="https://github.com/ccomkhj/test_reducer/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/ccomkhj/test_reducer/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-3.9%20|%203.10%20|%203.11%20|%203.12%20|%203.13-blue">
  <img alt="pytest" src="https://img.shields.io/badge/works%20with-pytest-0A9EDC">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green">
</p>

```console
$ uvx test-reducer

  Suite                29 tests · 9ms
  Mutants              31 mutants · 22 killed · 9 survived
  Score                71.0% mutation score
  Scope                commit ab73905 · 9 operators · verified on 15 mutants

  ✂  29 → 7 tests  (−76%)   same mutation score, same line coverage

  KEPT (7)  the tests that catch bugs
    tests/test_cart.py
      ✓ test_coupon_applies_discount     essential: only test that kills 3 mutants
      ✓ test_negative_price_raises       essential: only test that kills 2 mutants
      ✓ test_subtotal                    kills 5 mutants; chosen for the minimal set
      …
  REDUNDANT (22)  catch nothing the kept tests miss
    tests/test_cart.py
      ✗ test_new_cart_has_no_items            kills 0 mutants: assertions are missing or too weak
      ✗ test_free_shipping_large_order        duplicate of test_free_shipping_over_100 (same kills, same lines)
      ✗ test_add_negative_quantity_raises     subsumed by test_add_zero_quantity_raises
      ✗ test_subtotal_two_items               covered by test_subtotal + test_negative_price_raises
      …
  SURVIVING MUTANTS (9)  bugs no test catches
    shop/cart.py:11  price < 0  →  price <= 0
    shop/cart.py:29  amount >= 50  →  amount > 50
      …
```

<sub>Real output for [`examples/shop`](examples/shop), a small cart module with the kind of tests an eager agent writes.</sub>

## Why

Coding agents write tests quickly and don't know when to stop. The result is suites full of near-copies:
ten tests that call `add()` the same way, `assert result is not None`, `assert isinstance(x, float)`.
These tests slow down CI and make refactoring harder, and the high test count gives false confidence.

**Coverage can't tell you which tests are redundant.** Two tests can execute the same lines while only
one of them checks the result.

test-reducer asks a sharper question: **which tests catch bugs?** It plants hundreds of small bugs
(*mutants*) in your code, records which tests fail for each one, and computes **the smallest set of
tests that still catches every bug the full suite catches** while also covering every line the full
suite covers. Every other test gets a reason for being redundant.

## Quick start

```bash
pip install test-reducer        # or: uvx test-reducer / pipx run test-reducer
cd your-project
test-reducer                    # no config needed
```

test-reducer finds your code (`src/` layout or top-level packages), uses your project's virtualenv (the
active one, `./.venv`, or `./venv`), and runs your existing pytest setup. Your files are never modified
during analysis.

Then pick what to do with the result. Start with the reversible option:

```bash
pytest --reduced               # run only the kept tests (fast CI, pre-commit); nothing is deleted
test-reducer prune             # preview a diff that deletes the redundant tests
test-reducer prune --write     # apply it (refuses files with uncommitted changes)
test-reducer report -f agent   # a prompt for your coding agent: close the gaps, don't bloat the suite
test-reducer report -f markdown > reduction.md   # for a PR description
```

### Review an agent's PR: `--since`

The everyday question is not "which of my 2,000 tests are redundant?" but "which of the 40 tests the
agent just added are worth keeping?". On a PR it prints something like:

```console
$ test-reducer --since main

  ✂  31 of 40 tests changed since main add nothing   the existing suite already catches every bug they catch
```

Only tests in files changed since the merge base (plus uncommitted and untracked files) are judged.
Every other test is treated as required, and only mutants those tests reach are run, so this is much
faster than a full analysis.

## What it tells you

| Verdict | Meaning | What to do |
|---|---|---|
| ✓ **essential**: *only test that kills N mutants* | Irreplaceable. Remove it and a bug goes unnoticed. | Keep. |
| ✓ **essential**: *only test that runs N lines* | The only test that executes some code. | Keep, and consider strengthening it. |
| ✓ **chosen for the minimal set** | Not unique, but one of the tests the minimal set needs. Another set of the same size may exist. | Keep. |
| ✓ **pinned** | `@pytest.mark.keep` or a `keep = ["…"]` pattern. Never removed. | Use it for regression tests and contract tests. |
| ✗ **kills 0 mutants** | Runs your code but notices no change in behaviour: no or weak assertions. | Delete it, or fix its assertions. |
| ✗ **duplicate of X** | Kills exactly the same mutants and runs exactly the same lines as X. | Delete it. |
| ✗ **subsumed by X** / **covered by X + Y** | Kept tests together catch everything this test catches. | Delete it, or merge it into a `parametrize`. |
| ⚠ **flaky** / **failing** | Outcome changed between baseline runs, or failed without mutations. Never analysed, never removed. | Fix it first. |
| 🧟 **surviving mutant** | A bug none of your tests catch. | Write *one* targeted test (`report -f agent` helps). |
| 🧟 **import-time survivor** | A surviving mutant in module-level code (a constant, a lookup table). Every test "reaches" it just by importing, so it may simply be unused by anything tested. | Test the code that reads it, or mark the line `# pragma: no mutate`. |

## How it works

```
 ┌──────────────┐   ┌───────────────┐   ┌──────────────────┐   ┌──────────────┐   ┌──────────────┐
 │ 1. baseline  │──►│ 2. mutate     │──►│ 3. kill matrix   │──►│ 4. reduce    │──►│ 5. verify    │
 │ run twice,   │   │ AST operators,│   │ every mutant vs  │   │ set cover:   │   │ re-run kept  │
 │ per-test     │   │ drop arid and │   │ EVERY test that  │   │ killed       │   │ tests on what│
 │ coverage     │   │ equivalent    │   │ reaches it       │   │ mutants+lines│   │ removed ones │
 └──────────────┘   └───────────────┘   └──────────────────┘   └──────────────┘   └──────────────┘
```

1. **Baseline.** Runs your suite twice and records each test's outcome, duration, and the lines it
   executes (`sys.monitoring` on Python 3.12+, nearly free). A test whose outcome changes between runs
   is flagged **flaky** and never credited with a kill, because a flaky test looks like a unique killer.
2. **Mutate.** Generates mutants from your source AST: boundary shifts, flipped operators, negated
   conditions, `return None`, removed calls, changed constants. Noise is removed before anything runs:
   docstrings, annotations, `if TYPE_CHECKING:`, `__main__` blocks, logging/`print`/`warnings.warn`
   calls and `# pragma: no mutate` lines are skipped, and mutants that compile to the same bytecode as
   the original (equivalent) or as another mutant (duplicate) are dropped.
3. **Kill matrix.** Unlike mutation-score tools, which stop at the first failing test, test-reducer
   runs *every* test that reaches the mutated line, because reduction needs to know every killer. A
   warm pytest process collects your suite once and forks per mutant; the child swaps in the mutated
   function's code object, so there is no interpreter or pytest start-up per mutant. Mutants in
   module-level code fall back to a fresh subprocess (`--isolate` forces that everywhere). Files on
   disk are never changed. Hanging tests are stopped by a timeout and count as kills. A mutant that
   makes its module fail to import credits no test and is reported as *breaks import*, outside the
   score.
4. **Reduce.** Weighted set cover: pinned and essential tests first, then greedy, then a pass that
   drops any kept test the others already make redundant. The reduced suite **kills the same mutants
   and covers the same lines** as the full suite (`--no-keep-coverage` drops the coverage requirement).
   `--optimize time` minimises runtime instead of test count.
5. **Verify.** The kept tests are run again against every mutant that a removed test killed. Kills
   that don't reproduce are dropped from the matrix and the reduction is solved again, so the claim
   "same mutation score" is checked, not assumed.

## Use it in CI

```yaml
# .github/workflows/test-reducer.yml
- uses: actions/checkout@v4
- uses: actions/setup-python@v5
  with: { python-version: "3.13" }
- run: pip install -e . pytest
- uses: ccomkhj/test_reducer@main
  with:
    args: --fail-under 70
```

On GitHub Actions the Markdown report is added to the job summary automatically. `--fail-under`
exits with code 1 when the mutation score drops below the threshold, which also makes a good quality
gate for agent-written PRs.

## Use it with coding agents

```bash
test-reducer report -f agent | claude -p     # or paste it into Cursor / Copilot / Codex
```

The prompt lists each surviving mutant with its source context. It tells the agent to write the
*fewest* tests that kill those mutants, assert exact values, and not repeat checks that already exist.
It also lists the redundant tests. Afterwards, run `test-reducer` again to confirm the score went up and
the new tests aren't redundant.

## Configuration

Everything is optional. Put it in `pyproject.toml`:

```toml
[tool.test-reducer]
source = ["src/mypkg"]               # what to mutate (default: auto-detect)
tests = ["tests"]                    # what to run (default: pytest's own discovery)
exclude = ["src/mypkg/_vendor/*"]    # source globs to skip
python = ".venv/bin/python"          # interpreter with your dependencies (default: auto)
pytest-args = ["-m", "not slow"]
jobs = 8                             # parallel workers (default: CPU count)
keep = ["tests/contract/*"]          # nodeid globs that are never removed (also: @pytest.mark.keep)
baseline-runs = 2                    # runs used to detect flaky tests
verify = true                        # re-check the reduction against the removed tests' kills
isolate = false                      # true: fresh subprocess per mutant instead of the fork server
keep-coverage = true                 # also preserve line coverage (default: true)
optimize = "count"                   # "count" = fewest tests, "time" = fastest suite
operators = []                       # subset of `test-reducer operators` (default: all)
max-mutants = 500                    # random sample for a quick look on big codebases
fail-under = 70                      # minimum mutation score (%)
plugins = ["myproject.mutators"]     # modules registering custom operators/reporters
```

Most options are also CLI flags: `test-reducer run -h`.

## Extending

test-reducer is a small pipeline with a registry at every stage, so you can add to one stage without
forking the others.

| You want to add | Implement | Register in |
|---|---|---|
| a mutation operator | `Operator.mutate(node)` → `(new_node, description)` | `@test_reducer.mutation.register` |
| a report format | `render(report, **opts) -> str` | `@test_reducer.report.register("name")` |
| a reduction algorithm (ILP, flaky-aware…) | `strategy(problem, optimize) -> kept` | `test_reducer.reduce.STRATEGIES` |
| a test framework / execution model | `Runner` (`run`, `run_mutant`) | `test_reducer/runner/` |

```python
# myproject/mutators.py  ->  plugins = ["myproject.mutators"]
import ast, copy
from test_reducer.mutation import Operator, register

@register
class MinMax(Operator):
    name = "min-max"
    description = "min(...) <-> max(...)"
    node_types = (ast.Call,)

    def mutate(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in ("min", "max"):
            new = copy.copy(node)
            new.func = ast.Name("max" if node.func.id == "min" else "min", ast.Load())
            yield new, f"{node.func.id} -> {new.func.id}"
```

The `.test-reducer/report.json` file (the full kill matrix, coverage, and verdicts) is a stable,
versioned contract. Build dashboards, bots, or IDE integrations on it. The Python API is just as small:

```python
from test_reducer import Config, analyze

report = analyze(Config.load("path/to/project"))
print(report.summary.mutation_score, [t.nodeid for t in report.redundant])
```

<details>
<summary><b>Code map</b></summary>

```
src/test_reducer/
├── cli.py             commands: run · report · prune · operators
├── config.py          pyproject + CLI settings, source auto-detection
├── core.py            the pipeline: baseline → mutants → kill matrix → reduction → verification
├── model.py           Report / TestResult / Mutant (JSON contract)
├── mutation/          AST mutation operators (registry) and engine
├── runner/            fork server / subprocess runner + in-process worker plugin (coverage, hot-patching)
├── _git.py            --since, clean-tree checks, commit stamping
├── reduce.py          set-cover strategies (registry)
├── report/            console · markdown · json · agent renderers (registry)
├── prune.py           AST-based deletion of redundant tests
└── pytest_plugin.py   `pytest --reduced`
```
</details>

## What "redundant" means, and what it doesn't

test-reducer's guarantee is precise and deliberately narrow: **at this commit, with these mutation
operators, the kept tests kill every mutant and cover every line the full suite does.** Every report
is stamped with that scope.

That is not the same as "finds every bug the full suite finds". Research on test-suite reduction says:

- Killed mutants are a better reduction criterion than coverage: mutation-based reductions stay
  stable across later versions, coverage-based ones less so
  ([Shi et al., FSE 2014](https://users.ece.utexas.edu/~gligoric/papers/ShiETAL14EvolRed.pdf)).
- But reduced suites replayed on *real* CI failures missed **up to 52%** of failed builds, more than
  any mutant or coverage metric predicted
  ([Shi et al., ISSTA 2018](https://mir.cs.illinois.edu/marinov/publications/ShiETAL18TSRinReal.pdf)).
- Test *selection* (skip tests for this run) loses far less than permanent *deletion*
  ([Shi et al., FSE 2015](https://mir.cs.illinois.edu/marinov/publications/ShiETAL15ReductionSelection.pdf)).

So the tool is built to be conservative:

- **Deselect before you delete.** `pytest --reduced` in fast CI and pre-commit, the full suite on
  `main` or nightly. It is the recommended workflow.
- **`pytest --reduced` knows when it is stale.** If a source file or `conftest.py` changed since the
  analysis, it runs the full suite and tells you to re-run test-reducer. If a test file changed, all
  of its tests run. Tests newer than the analysis always run.
- **`prune` is a reviewable diff.** Dry-run by default; `--write` refuses files with uncommitted
  changes so `git diff` / `git checkout` always show and undo exactly what it did.
- **Pin what mutants can't see.** A test can matter for reasons mutants don't model: performance, real
  integrations, regressions for a specific issue, documenting an API. Mark it `@pytest.mark.keep` or
  add a pattern to `keep = ["tests/contract/*"]`.
- **Interrupted runs are labelled.** Ctrl-C or SIGTERM (e.g. a CI timeout) saves what was measured
  as a *partial* report; `prune` refuses it and `pytest --reduced` runs the full suite.
- **Sampling is labelled.** `--max-mutants` makes the run faster but makes more tests look redundant;
  the report says so.

Other things to know:

- **Survivors are sometimes equivalent mutants**, changes that can't alter behaviour, such as
  `raise KeyError` → `pass` right before a `del` that raises `KeyError` anyway. Mark the line
  `# pragma: no mutate`.
- **Speed.** The fork server makes each mutant cost roughly the tests that reach it; module-level
  mutants need a fresh process and run every test. A lower-bound estimate is printed before the
  mutant phase starts. For a first look at a big codebase use `--max-mutants 300`, or `--since main`
  on a PR.
- **Fork safety.** If your tests start threads or hold connections at collection time and results look
  wrong, run with `--isolate` (one fresh process per mutant, slower but fully isolated).
- **Parametrized tests** are pruned only when every case is redundant. Otherwise the redundant cases are
  listed for you to remove by hand.

## How is this different from mutmut / cosmic-ray / pytest-gremlins?

Those tools produce a **mutation score**: how strong is your suite? To do that fast they stop at the
first test that kills each mutant, so they can't tell you which tests are interchangeable.
test-reducer builds the **complete mutant × test kill matrix** and uses it to act on the suite: which
tests carry the score, which ones add nothing, and the evidence for each verdict. Coverage-based
deduplication can't do this either: two tests can run the same lines while only one checks the result.

| | mutation score | full kill matrix | per-test verdicts | deselect / prune | PR mode |
|---|:-:|:-:|:-:|:-:|:-:|
| mutmut, cosmic-ray, pytest-gremlins | ✓ | | | | |
| coverage-based dedup | | | ~ | | |
| **test-reducer** | ✓ | ✓ | ✓ | ✓ | ✓ |

## Roadmap

- [x] Warm fork-server runner (no interpreter start-up per mutant)
- [x] `--since main`: judge only the tests a PR adds
- [x] Flaky gating, post-reduction verification, staleness checks
- [ ] Incremental runs: reuse matrix cells for unchanged code and tests
- [ ] Claude Code plugin / MCP server: "reduce the tests you just wrote"
- [ ] Merge suggestions: turn duplicate groups into one `parametrize`d test
- [ ] Exact ILP strategy for small suites
- [ ] Export to [mutation-testing-elements](https://github.com/stryker-mutator/mutation-testing-elements) HTML report
- [ ] `unittest` runner

Ideas and PRs welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT
