#!/bin/bash
set -euo pipefail
sha256sum -c --quiet freeze.sha256
r=$PWD/runs/${1:?new pilot id}
mkdir -p runs
mkdir "$r"
mkdir -p "$r"/{net,home/.codex,log}
export PM_WORK="$r/work"
source ./run.sh
prior=/data/zljj/regen-runs/codex-lowering-v2dev-single-20261231-001
cp "$prior/net/connect.py" "$r/net/"
cp "$prior/relay.py" "$r/"
cp pilot.prompt "$r/prompt"
sha256sum basic/* dataset/task/benchmark.json "$r/prompt" image.id >"$r/log/binding"
(cd "$r"; exec python3 relay.py) >"$r/log/relay" 2>&1 &
relay=$!
trap 'kill "$relay" 2>/dev/null || true' EXIT
cat >"$r/start" <<'RUN'
set -eu
export PATH="/runtime:$PATH"
python3 -B /internal/net/connect.py >&2 &
sleep 1
codex login status >&2
./pm resources >&2
test "$(./pm list|wc -l)" = 851
exec timeout -k 15 900 codex exec --json --skip-git-repo-check --cd /work --dangerously-bypass-approvals-and-sandbox --model gpt-6.3-astra -c 'model_reasoning_effort="low"' -c features.multi_agent=false -c features.multi_agent_v2=false -c 'web_search="disabled"' - </prompt
RUN
date -u >"$r/log/start"
docker run --name "sekvm-$1" "${opts[@]}" \
  -v /data/zljj/regen-runs/codex-v4-comparison-20261215-src/pinned-codex:/runtime:ro \
  -v "$r/net:/internal/net:ro" -v "$r/home:/agent-home" \
  -v "$HOME/.codex/auth.json:/agent-home/.codex/auth.json:ro" \
  -e HOME=/agent-home -e CODEX_HOME=/agent-home/.codex \
  -e HTTPS_PROXY=http://127.0.0.1:17860 -e https_proxy=http://127.0.0.1:17860 \
  -v "$r/start:/start:ro" -v "$r/prompt:/prompt:ro" "$image" bash /start \
  >"$r/log/events.jsonl" 2>"$r/log/stderr"
date -u >"$r/log/end"
sha256sum -c --quiet "$r/log/binding"
