#!/bin/sh
# Seed static assets on first start, read optional files from the state folder, wait for the Attendee API key, run the server.
set -e
mkdir -p "$MOM_DATA" "$MOM_HOME/static" "$MOM_HOME/secrets"
[ -n "$(ls -A "$MOM_HOME/static" 2>/dev/null)" ] || cp -r /opt/mom_static/. "$MOM_HOME/static/"
[ -z "$MOM_PUBLIC_BASE" ] && [ -f "$MOM_HOME/public_base" ] && export MOM_PUBLIC_BASE="$(cat "$MOM_HOME/public_base")"
[ -z "$MOM_GOOGLE_AUDIENCES" ] && [ -f "$MOM_HOME/google_audiences" ] && export MOM_GOOGLE_AUDIENCES="$(cat "$MOM_HOME/google_audiences")"
i=0; while [ ! -s "$MOM_HOME/secrets/attendee_api_key" ] && [ $i -lt 120 ]; do [ $i -eq 0 ] && echo "waiting for the Attendee API key (attendee-init)"; i=$((i+1)); sleep 2; done
exec python -m uvicorn mom.app:app --host 0.0.0.0 --port "${MOM_PORT:-8970}" --log-level warning --no-proxy-headers --timeout-graceful-shutdown 20
