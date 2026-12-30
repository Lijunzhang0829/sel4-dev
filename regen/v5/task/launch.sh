#!/bin/bash
set -eu
test -e /.dockerenv && test "$(id -u)" = 0 || exit 2
test "$HARNESS_UID" -gt 0
test "$HARNESS_GID" -gt 0
test "$CAMPAIGN_SECONDS" -gt 0
test -n "$CAMPAIGN_ID"
test -x /runtime/codex
test -f /task/benchmark.json
test ! -e /log/start.json
# The read-only task mount fixes the distribution before any services start.
if [[ -f /task/verification-only ]]; then
    export PM_ARM=${PM_ARM-codex}
    [[ "$PM_ARM" == codex ]] || exit 2
    for tool in board.py reuse_extension.py prepare_facts.py proof_library.py assistance.py; do
        [[ ! -e /work/$tool ]] || { echo "Unexpected tool in basic workspace: $tool" >&2; exit 2; }
    done
    [[ ! -e /task/theory-plan.json && ! -e /task/initial-plan.json ]] || exit 2
elif [[ ${PM_ARM-} == codex && ${PM_ALLOW_METHOD_TOOLS-0} != 1 ]]; then
    echo "Codex requires the basic distribution. Explicitly opt into the tools control with PM_ALLOW_METHOD_TOOLS=1." >&2
    exit 2
fi
finish() { code=$?; date -u +%FT%TZ >/log/finished-at; printf '%s\n' "$code" >/log/exit-code; }
trap finish EXIT
date -u +%FT%TZ >/log/started-at
groupadd -g "$HARNESS_GID" harnessgroup || getent group "$HARNESS_GID"
useradd -u "$HARNESS_UID" -g "$HARNESS_GID" -M -d /agent-home -s /bin/bash harnessagent
chown -hRP harnessagent /work
groupadd nativegate
usermod -aG nativegate harnessagent
install -d -m 755 /run/native-gate
install -m 660 -o root -g nativegate /dev/null /run/native-gate/admit.lock
export PM_MAX_AGENTS=${PM_MAX_AGENTS-3}
[[ "$PM_MAX_AGENTS" =~ ^[1-9][0-9]*$ ]] || exit 2
PM_NATIVE_SLOTS=$(python3 -I -B /task/capacity.py)
export PM_NATIVE_SLOTS
[[ "$PM_NATIVE_SLOTS" =~ ^[1-9][0-9]*$ ]] || exit 2
printf '%s\n' "$PM_NATIVE_SLOTS" >/run/native-gate/capacity
for ((slot=1; slot<=PM_NATIVE_SLOTS; slot++)); do
    install -m 660 -o root -g nativegate /dev/null "/run/native-gate/slot-$slot.lock"
done
chgrp nativegate /root /root/.isabelle
chmod g+x /root /root/.isabelle
install -d -m 755 -o harnessagent -g "$HARNESS_GID" /agent-home/.isabelle/etc
cat > /agent-home/.isabelle/etc/settings <<'SETTINGS'
ML_OPTIONS="-H 256 --maxheap 8192 --stackspace 64 --gcthreads 4"
ISABELLE_TOOL_JAVA_OPTIONS="-Djava.awt.headless=true -Xms128m -Xmx2g -Xss8m"
init_components "/root/.isabelle/contrib" "$ISABELLE_HOME/Admin/components/main"
init_components "/root/.isabelle/contrib" "$ISABELLE_HOME/Admin/components/bundled"
ISABELLE_HEAPS_SYSTEM="/parent-heaps"
SETTINGS
chown harnessagent /agent-home/.isabelle/etc/settings
export CODEX_HOME=/agent-home/.codex L4V_ARCH=ARM
export PATH=/task/bin:/runtime:/runtime/codex-path:/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
PM_AGENT=supervisor PM_SERVICE=toolchain runuser -u harnessagent -- isabelle getenv ML_SYSTEM ML_IDENTIFIER ISABELLE_JDK_HOME >/log/toolchain.txt
PM_AGENT=supervisor PM_SERVICE=toolchain runuser -u harnessagent -- isabelle version >>/log/toolchain.txt
runuser -u harnessagent -- /runtime/codex --version >>/log/toolchain.txt
chown root:root /log
chmod 755 /log
export PYTHONPATH=/internal/tooling
# A fresh campaign and a restore use the same frozen parent. Account for this
# preparation separately from both the reconstruction and active model budgets.
if [[ ! -f /task/verification-only ]] && { [[ -f /semantic-base/ROOT ]] || compgen -G '/parent-heaps/*/Semantic_Base' >/dev/null; }; then
    PM_AGENT=supervisor PM_SERVICE=probe-index runuser -u harnessagent -- \
        python3 -B /work/prepare_facts.py >/log/foundation.json
fi
if [[ -f /log/resume.json && ${PM_CHECKER_POLICY-choice} == choice && ${PM_RECONSTRUCT-1} == 1 ]] &&
   python3 -I -c 'import json,sys; sys.exit(0 if json.load(open("/log/resume.json"))["verified_targets"] else 1)'; then
    exec python3 -I -B /task/prewarm/start.py
fi
exec python3 -B /task/agent_harness_campaign.py
