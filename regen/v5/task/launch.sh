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
finish() { code=$?; date -u +%FT%TZ >/log/finished-at; printf '%s\n' "$code" >/log/exit-code; }
trap finish EXIT
date -u +%FT%TZ >/log/started-at
groupadd -g "$HARNESS_GID" harnessgroup || getent group "$HARNESS_GID"
useradd -u "$HARNESS_UID" -g "$HARNESS_GID" -M -d /agent-home -s /bin/bash harnessagent
chown -R harnessagent /work
groupadd nativegate
usermod -aG nativegate harnessagent
install -d -m 755 /run/native-gate
install -m 660 -o root -g nativegate /dev/null /run/native-gate/admit.lock
export PM_MAX_AGENTS=${PM_MAX_AGENTS-3}
[[ "$PM_MAX_AGENTS" =~ ^[1-9][0-9]*$ ]] || exit 2
export PM_NATIVE_SLOTS=${PM_NATIVE_SLOTS-4}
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
exec python3 -B /task/agent_harness_campaign.py
