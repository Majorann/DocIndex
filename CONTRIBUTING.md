# Contributing to DocIndex

Use Python 3.12 and run commands from the repository root. Keep source documents, indexes, model caches and personal paths out of commits and issue reports. Use synthetic data when reporting a parsing problem.

## Local checks

```sh
python -m unittest discover -s doc-index/tests -v
python -m pip wheel --no-deps . --wheel-dir dist
python -m pip install --no-deps .
doc-index --root examples/documents init --strict
doc-index --root examples/documents search "library" --json
doc-index --root examples/documents verify --strict
```

Use a fresh virtual environment for package checks. The first command runs with the standard library and skips optional XLSX, DOC, MSG and RTF checks when their packages are missing. To include spreadsheet and PDF readers without the model stack, use the versions in [requirements.txt](doc-index/requirements.txt).

Install `python -m pip install -r doc-index/requirements-mcp.txt` before discovery to run the optional MCP integration tests. These launch subprocesses with temporary indexes and the official Python client.

The [GitHub workflow](.github/workflows/checks.yml) runs unit tests and checks installation on Windows and Linux. It builds the source archive, builds a wheel from that archive and checks installation in a clean environment. Download the resulting distributions and SHA256SUMS from the successful run for the release commit.

For branch and statement coverage, install `coverage>=7.10,<8` and the `office,pdf,mcp` extras. Set `DOCINDEX_SOURCE` to the absolute scripts directory and `COVERAGE_RCFILE` to the absolute path of `.coveragerc`. Run `python -m coverage run -m unittest discover -s doc-index/tests`, then `python -m coverage combine` and `python -m coverage report`. Absolute paths keep worker processes in scope when they use other working directories. CI reports branch and statement coverage separately in the JSON report and enforces 80% statement coverage overall and 90% in each critical index module listed in the workflow.

## Full Windows runtime

After [runtime setup](doc-index/references/runtime.md), run the tests and the separate scan check.

```powershell
# Enable this check with the MCP SDK and the local multilingual E5 model installed.
$env:DOC_INDEX_TEST_MODEL = "1"
& "$HOME\.doc-index-runtime\Scripts\python.exe" -m unittest discover -s doc-index/tests -v
& "$HOME\.doc-index-runtime\Scripts\python.exe" doc-index/tests/ocr_smoke.py
```

The smoke check generates a temporary Cyrillic PDF, PNG, JPEG and two-frame TIFF using Arial, verifies page and frame locators and reads cached text twice.

## Before submitting

- Describe the user-visible change and the checks you ran.
- Keep the [CLI contract](doc-index/references/cli.md) and both README versions in sync.
- Review `git status --short` and `git diff --cached --stat`. Check for documents, credentials, local paths and generated files.
- Document changes to cache validity and reindexing in [CHANGELOG.md](CHANGELOG.md).
