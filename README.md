# apimirage

LLMs use deprecated APIs up to 38% of the time — and ruff can't catch it.

`apimirage` is a tiny static checker that finds **hallucinated** and
**deprecated** API usage in Python code. It parses your file with `ast`,
collects calls and attribute accesses through imported names, then verifies each one
**for real** with `importlib` + `inspect.signature`. Imports execute module
top-level code; the checker does not call the APIs it inspects.

```bash
$ apimirage app.py
app.py:12: [ghost-api] requests.post_json -- attribute does not exist on the real module -- possibly hallucinated
app.py:27: [ghost-param] os.path.join(bogus=...) -- keyword argument 'bogus' is not accepted by the real signature
app.py:41: [deprecated] asyncio.coroutine -- API is deprecated: marked with __deprecated__ (PEP 702)
apimirage: 3 findings in 1 file
```

Zero dependencies. Python standard library only (`ast` + `importlib` + `inspect`).
Everything stays local.

## Install

```bash
pip install apimirage
```

Or from source:

```bash
git clone https://github.com/hahahahahahahahah6/apimirage
cd apimirage
pip install .
```

## Usage

```bash
apimirage file.py [more_files.py ...]
apimirage -f json src/
cat app.py | python3 -m apimirage -
python3 -m apimirage --version
apimirage --version
```

Directories are searched recursively for `.py` files in sorted order, skipping
hidden directories, `__pycache__`, `venv`, and `node_modules`; directory
symlinks are not followed and duplicate paths are scanned once. Use `-` to
read source from stdin. JSON output is written to stdout and its summary to
stderr; `--quiet` suppresses the summary.

Exit codes: `0` = clean, `1` = findings, `2` = input or usage error (including
missing files, syntax errors, and decoding errors). Readable files are still
scanned when another file fails.

Finding kinds:

| kind | meaning |
|---|---|
| `ghost-module` | the imported module cannot be imported at all — likely hallucinated |
| `ghost-api` | the module is real, but the attribute doesn't exist on it — likely hallucinated |
| `ghost-param` | the real signature rejects a keyword, duplicate argument, or excess positional arguments |
| `deprecated` | the API advertises deprecation (`__deprecated__` per PEP 702, or a "deprecated" docstring) |
| `unverifiable` | the import itself raised an unexpected error, so existence couldn't be confirmed |

It also works as a library:

```python
from apimirage import check_file

result = check_file("app.py")
for finding in result.findings:
    print(finding.one_line())
```

## Why not ruff / pylint?

Ruff and pylint are **static rule engines**: they match code against a fixed
list of known-bad patterns. That works for style and for APIs they already know
about, but it fundamentally can't answer the two questions that matter for
AI-generated code:

1. **"Does this API actually exist?"** — An LLM can invent a perfectly
   plausible name (`requests.post_json`, `pd.read_excel_sheets`) that no rule
   list contains. Ruff sees a valid-looking call and stays silent. `apimirage`
   really imports the module and checks the attribute, so a hallucination is
   caught no matter how convincing it looks.
2. **"Is this real API already deprecated?"** — Deprecation is a property of the
   installed library version, not of your source text. A rule engine would need
   a constantly updated database of every library's deprecations. `apimirage`
   reads the deprecation signals off the live objects themselves
   (`__deprecated__`, deprecation docstrings), so it tracks whatever you have
   installed.

The trade-off is deliberate: `apimirage` only verifies names that are statically
resolvable through imports, and importing a module does run its top-level code
(it never *calls* anything). Dynamic `getattr`, monkeypatching, and
version-specific APIs can produce false negatives or positives — see
Limitations below.

Scopes and shadowing are respected: local parameters and other bindings hide
imports, closures can see enclosing imports, and methods do not see class-scope
names. Simple aliases of imports and their attributes are followed. Imports in
`if TYPE_CHECKING`, `if typing.TYPE_CHECKING`, `if False`, and try bodies
with an import-error-catching handler are optional; their else and fallback
branches are checked normally. Calls through available optional imports are
still checked. Attribute reads, decorators, bases, defaults, and annotations
are checked as well as calls; assignment and deletion targets are skipped.
Signature checks cover explicit keywords, excess positional arguments, and
arguments supplied both positionally and by keyword when introspection permits.

## Limitations

- Dynamic access (`getattr(mod, name)`) and monkeypatched attributes are
  invisible to the checker.
- An API that exists in your installed version but not in your deployment
  target (or vice versa) will be judged against what's installed here.
- Importing a module executes its top-level code. `apimirage` never calls your
  functions, but a module with heavy import-time side effects will run them.
- Star imports and names made unresolvable by shadowing or multiple bindings
  are skipped. Missing required arguments are not checked.

## Development

```bash
python3 -m unittest discover -s tests -v   # 31 tests, stdlib only
python3 -m build                            # build sdist + wheel
```

## License

MIT — see [LICENSE](LICENSE).
