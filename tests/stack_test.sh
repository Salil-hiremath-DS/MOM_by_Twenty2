#!/bin/bash
# Whole stack with fake speech/minutes endpoints: start, health, sign-in walls, and real Chrome bots spread over two workers.
# Run from the repository folder after ./bootstrap/setup.sh, with .env pointing at the fakes (http://fakes:18990, ws://fakes:18990, http://fakes:18992/v1).
cd "$(dirname "$0")/.."; . ./.env
DC="docker compose -f docker-compose.yml -f tests/stack.override.yml"; P=0; F=0
ok(){ if [ "$2" = 1 ]; then echo "PASS $1"; P=$((P+1)); else echo "FAIL $1  $3"; F=$((F+1)); fi; }
has(){ case "$1" in *"$2"*) echo 1;; *) echo 0;; esac; }
$DC up -d --no-build --scale bot-worker=2 --wait --wait-timeout 150 >/dev/null 2>tests/up.log; ok "stack starts and is healthy" $([ $? = 0 ] && echo 1 || echo 0) "$(tail -3 tests/up.log)"
OUT=$(curl -s localhost:$MOM_HOST_PORT/health); ok "health from outside shows only ok" $([ "$OUT" = '{"ok":true}' ] && echo 1 || echo 0) "$OUT"
IN=$($DC exec -T mom curl -s localhost:8970/health); ok "health from inside shows details" "$(has "$IN" disk_free_gb)" "$IN"
PX=$($DC exec -T mom curl -s -H 'X-Forwarded-For: 1.2.3.4' localhost:8970/health); ok "request through a proxy is not local" $([ "$PX" = '{"ok":true}' ] && echo 1 || echo 0) "$PX"
C=$($DC exec -T mom curl -s -o /dev/null -w '%{http_code}' -H 'X-Real-IP: 1.2.3.4' -H 'x-dev-user: a@example.com' localhost:8970/api/v1/meetings); ok "no sign-in through a proxy -> 401" $([ "$C" = 401 ] && echo 1 || echo 0) "$C"
C=$($DC exec -T mom curl -s -o /dev/null -w '%{http_code}' -H 'content-type: application/json' -d '{bad' localhost:8970/api/v1/join); ok "broken JSON -> 400" $([ "$C" = 400 ] && echo 1 || echo 0) "$C"
D=$($DC exec -T attendee-app python -c "import django,os;django.setup();from django.conf import settings as s;print(s.DEBUG,s.CELERY_TASK_ROUTES['bots.tasks.run_bot_task.run_bot']['queue'])" 2>/dev/null | tail -1); ok "bot API runs without debug, bots have their own queue" $([ "$D" = "False bots" ] && echo 1 || echo 0) "$D"
bots(){ $DC exec -T mom python -c "
import sqlite3
c=sqlite3.connect('file:/mom/data/mom.sqlite3?mode=ro',uri=True); print(c.execute(\"select count(*) from events where kind='bot_created'\").fetchone()[0])"; }
T=$($DC exec -T mom python -c "import os;from mom import config as C;print(C.asr_headers().get('Authorization')=='Bearer '+os.environ['SIMPLISMART_AUTH_TOKEN'])"); ok "speech token comes from .env" $([ "$T" = True ] && echo 1 || echo 0) "$T"
B0=$(bots)
for i in a b c d; do $DC exec -T mom curl -s -X POST -H 'content-type: application/json' -H 'x-dev-user: tester@example.com' -d "{\"meeting_url\":\"https://meet.google.com/zzz-qqq$i-zzz\",\"lang\":\"auto\"}" localhost:8970/api/v1/join >/dev/null & done; wait
sleep 25
N=$(( $(bots) - B0 )); ok "4 bots accepted with the ws://mom:8970 callback" $([ "$N" = 4 ] && echo 1 || echo 0) "$N"
W=0; for c in $($DC ps -q bot-worker); do n=$(docker logs $c 2>&1 | grep -c "Running bot"); echo "     worker started $n bots, Chrome opened Meet $(docker logs $c 2>&1 | grep -c "Trying to join meeting at") times, debug recordings: $(docker logs --since 1m $c 2>&1 | grep -c "Starting debug screen")"; [ "$n" -gt 0 ] && W=$((W+1)); done; ok "both workers took bots" $([ $W = 2 ] && echo 1 || echo 0) "$W"
B=$($DC exec -T db-backup sh -c 'ls /mom/backups | grep -c sqlite3'); ok "database copy written" $([ "${B:-0}" -ge 1 ] && echo 1 || echo 0) "$B"
echo "== $P passed, $F failed"; echo "stop with: $DC down"
