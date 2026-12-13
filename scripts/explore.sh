#!/usr/bin/env bash
# Opens a warehouse in DuckDB's browser UI (http://localhost:4213), read-only.
#   pnpm explore:demo   the demo warehouse that `pnpm demo` builds
#   pnpm explore        the published warehouse, downloaded with your AWS
#                       profile from .env into data/published/ first
# The warehouse is attached read-only rather than opened in read-only mode:
# that mode would also stop the UI saving its own state, and it fails to start.
set -euo pipefail
cd "$(dirname "$0")/.."

# env_value KEY: KEY's value in .env (written by deploy/setup.sh as KEY='value').
env_value() {
  [[ -f .env ]] || return 0
  grep -E "^$1=" .env | tail -n1 | sed -E "s/^$1=//; s/^'(.*)'$/\1/"
}

file=${1:?usage: explore.sh <warehouse file> | published}
if [[ "$file" == published ]]; then
  aws_args=(--profile "$(env_value AWS_PROFILE)" --region "$(env_value AWS_DEFAULT_REGION)")
  uri=$(aws "${aws_args[@]}" cloudformation describe-stacks --stack-name Duckbill \
    --query "Stacks[0].Outputs[?OutputKey=='PublishedUri'].OutputValue" --output text)
  file=data/published/warehouse.duckdb
  mkdir -p "$(dirname "$file")"
  aws "${aws_args[@]}" s3 cp "$uri" "$file"
fi
[[ -f "$file" ]] || { echo "No warehouse at $file (for the demo, run pnpm demo)" >&2; exit 1; }
exec duckdb -cmd "attach '$(realpath "$file")' as warehouse (read_only)" -ui
