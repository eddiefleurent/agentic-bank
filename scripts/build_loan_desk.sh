#!/usr/bin/env bash
# Build the AgentCore Runtime zip for the loan desk (direct code deployment: arm64, Python 3.14).
#
#   scripts/build_loan_desk.sh            -> build/loan_desk.zip
#
# Terraform (infra/app/loan_desk.tf, loan_desk_enabled = true) uploads it to S3 and points the
# Runtime at it. Wheels only (--only-binary), for linux arm64, never this machine's platform.
# The shopper group is the customer's side and is never in this zip.
# manylinux_2_28, not 2014 as the investigator: greenlet (a SQLAlchemy dependency) ships
# no older aarch64 wheel for Python 3.14.
set -euo pipefail
cd "$(dirname "$0")/.."
out=build/loan_desk
rm -rf "$out" build/loan_desk.zip
mkdir -p "$out"
uv export --only-group loan-desk --no-hashes --no-emit-project > build/loan-desk-req.txt
uv pip install --quiet --python-platform aarch64-manylinux_2_28 --python-version 3.14 \
  --only-binary=:all: --target "$out" -r build/loan-desk-req.txt
cp -r src/agentic_bank "$out/"
cat > "$out/main.py" <<'PY'
from agentic_bank.lending.server import main

main()
PY
find "$out" -name __pycache__ -prune -exec rm -rf {} +
chmod -R u=rwX,go=rX "$out"
(cd "$out" && zip -qr ../loan_desk.zip .)
du -h build/loan_desk.zip
