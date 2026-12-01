#!/bin/sh
# Run as the host operator after installing the private configuration below.
set -eu
cd "$(dirname "$0")/../.."
compose() { docker compose --project-name magr-group -f deploy/super-agent-v1/compose.yaml "$@"; }
case "${1:-}" in
  start)
    compose up -d --wait
    systemctl daemon-reload
    systemctl enable --now mgar-group.service
    ;;
  stop)
    systemctl stop mgar-group.service
    compose stop
    ;;
  restart)
    systemctl restart mgar-group.service
    ;;
  status)
    compose ps
    systemctl status --no-pager mgar-group.service
    ;;
  *) echo "Usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
