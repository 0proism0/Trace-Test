#!/usr/bin/env bash
# Build the Flask real-project testbed (testbeds/flask + .venv-flask).
# The testbed is NOT committed to the repo; this script recreates it.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

FLASK_VERSION="${FLASK_VERSION:-3.1.3}"

echo "== downloading flask $FLASK_VERSION sdist from PyPI =="
rm -rf testbeds/flask /tmp/flask_sdist
mkdir -p testbeds
pip download "flask==$FLASK_VERSION" --no-deps --no-binary :all: -d /tmp/flask_sdist -q
tar -xzf "/tmp/flask_sdist/flask-$FLASK_VERSION.tar.gz" -C testbeds/
mv "testbeds/flask-$FLASK_VERSION" testbeds/flask

echo "== creating testbed venv (pytest 8: flask's suite uses removed pytest-9 internals) =="
python3 -m venv .venv-flask
.venv-flask/bin/pip install -q "pytest<9" pytest-timeout -e "testbeds/flask[async]" -e .

echo "== initializing git history + change branches =="
cd testbeds/flask
git init -q -b main
printf '__pycache__/\n.pytest_cache/\n.tbs/\n*.egg-info/\n' > .gitignore
git add -A
git -c user.name="tbs" -c user.email="tbs@local" commit -qm "baseline: flask $FLASK_VERSION from PyPI sdist"

# change-01: narrow runtime break (get_flashed_messages duplicates messages)
git checkout -q -b change-01-flash main
python3 - <<'EOF'
src = open("src/flask/helpers.py").read()
old = '    flashes = session.get("_flashes", [])'
assert old in src
open("src/flask/helpers.py", "w").write(src.replace(old, '    flashes = session.get("_flashes", []) * 2'))
EOF
git commit -qam "break: duplicate flashed messages"

# change-02: config-dict-key change (post-mortem 0001)
git checkout -q -b change-02-config main
python3 - <<'EOF'
src = open("src/flask/app.py").read()
old = '"SESSION_REFRESH_EACH_REQUEST": True,'
assert old in src
open("src/flask/app.py", "w").write(src.replace(old, '"SESSION_REFRESH_EACH_REQUEST": False,'))
EOF
git commit -qam "change: session refresh default off"

# change-03: comment-only change
git checkout -q -b change-03-comment main
python3 - <<'EOF'
src = open("src/flask/sessions.py").read()
old = "    def get_cookie_name(self, app: Flask) -> str:"
assert old in src
open("src/flask/sessions.py", "w").write(src.replace(old, old + "  # cookie name helper"))
EOF
git commit -qam "chore: comment on get_cookie_name"
git checkout -q main

echo "== recording traces =="
source "$ROOT/.venv/bin/activate"
tbs record --repo . --python "$ROOT/.venv-flask/bin/python"

echo "done. try: cd testbeds/flask && tbs select main..change-01-flash --explain"
