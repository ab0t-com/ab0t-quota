#!/usr/bin/env bash
# packaging-gate.sh — build the package and prove every install shape works from a FRESH venv.
#
# The release-blocking class this prevents: code that imports a module the package metadata does not
# declare for that install shape. It passes every test in a developer venv (which has everything) and
# breaks the first client: 0.6.10 shipped `import ab0t_quota` needing httpx (declared only in extras)
# and an SNS lifecycle transport needing boto3 (missing from [billing]).
#
# What it does:
#   1. builds a wheel from the COMMITTED tree (git archive HEAD — exactly what a tag ships; outside a
#      git checkout it uses the working tree, minus build/ dist/ *.egg-info);
#   2. for each install shape — none (no extra), billing, all — creates a fresh venv, installs the
#      wheel with that extra, and runs scripts/packaging_probe.py <shape> inside it: import the
#      package, construct a QuotaEngine; for billing/all construct a ResourceMeter on an SNS
#      LifecycleEmitter (needs boto3) and import the billing router's dependencies; for all also
#      aioboto3; for none, prove an SNS topic WITHOUT boto3 is refused at construction.
#   No check opens a network connection; installing the wheel's dependencies downloads them from
#   your package index (PIP_INDEX_URL / PIP_FIND_LINKS etc. are honoured as for any pip install).
#
# Usage:
#   bash scripts/packaging-gate.sh                 # all shapes
#   PACKAGING_GATE_EXTRAS="billing" bash scripts/packaging-gate.sh   # a subset
#   PYTHON=python3.12 bash scripts/packaging-gate.sh                 # the interpreter for the venvs
#
# Work dir: ${TMPDIR:-/tmp}/ab0t-quota-packaging-gate.* (left in place for inspection).
# Called by scripts/pre-publish.sh when a tag is being published (PRE_PUBLISH_TAG) or PACKAGING_GATE=1.
# Exit: 0 = every shape passed · 1 = a shape failed · 2 = usage / environment error.
set -euo pipefail
cd "$(dirname "$0")/.." || exit 2
REPO_ROOT="$(pwd)"

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
fi
command -v "$PY" >/dev/null 2>&1 || [ -x "$PY" ] || { echo "packaging gate: no Python interpreter ($PY)" >&2; exit 2; }

EXTRAS="${PACKAGING_GATE_EXTRAS:-none billing all}"
GATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ab0t-quota-packaging-gate.XXXXXX")"
echo "==> packaging gate (work dir: ${GATE_DIR})"

# 1. source tree → wheel
SRC="${GATE_DIR}/src"
mkdir -p "$SRC"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "    note: uncommitted changes are NOT in the wheel — the gate tests HEAD (what a tag ships)"
  fi
  git archive --format=tar HEAD | tar -x -C "$SRC"
else
  tar -c --exclude=./build --exclude=./dist --exclude='*.egg-info' --exclude=./.venv --exclude=./.git . | tar -x -C "$SRC"
fi
echo "==> building the wheel"
"$PY" -m pip wheel --quiet --no-deps --wheel-dir "${GATE_DIR}/dist" "$SRC" \
  || { echo "x PACKAGING GATE FAILED — the wheel did not build" >&2; exit 1; }
WHEEL="$(ls "${GATE_DIR}"/dist/ab0t_quota-*.whl 2>/dev/null | head -1)"
[ -n "$WHEEL" ] || { echo "x PACKAGING GATE FAILED — no ab0t_quota wheel in ${GATE_DIR}/dist" >&2; exit 1; }
echo "    ${WHEEL##*/}"

# 2. one fresh venv per install shape
failed=""
for shape in $EXTRAS; do
  case "$shape" in
    none) spec="$WHEEL"; label="ab0t-quota" ;;
    billing|all) spec="${WHEEL}[${shape}]"; label="ab0t-quota[${shape}]" ;;
    *) echo "packaging gate: unknown shape '$shape' (none | billing | all)" >&2; exit 2 ;;
  esac
  venv="${GATE_DIR}/venv-${shape}"
  echo "==> [${shape}] fresh venv + pip install ${label}"
  "$PY" -m venv "$venv"
  if ! "$venv/bin/python" -m pip install --quiet --disable-pip-version-check "$spec"; then
    echo "x [${shape}] pip install failed" >&2
    failed="$failed $shape"
    continue
  fi
  # Run the probe from OUTSIDE the source tree so `import ab0t_quota` resolves to the INSTALLED wheel.
  if ! (cd "$GATE_DIR" && "$venv/bin/python" "${REPO_ROOT}/scripts/packaging_probe.py" "$shape"); then
    echo "x [${shape}] probe failed" >&2
    failed="$failed $shape"
  fi
done

echo
if [ -n "$failed" ]; then
  echo "x PACKAGING GATE FAILED for:${failed} — a declared install shape cannot import / construct what the code needs." >&2
  echo "  Fix the dependency declarations in pyproject.toml (core dependencies or the extra), then re-run." >&2
  exit 1
fi
echo "==> packaging gate passed (${EXTRAS})"
