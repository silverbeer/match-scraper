#!/usr/bin/env bash
# Read alert records from the agent-state PVC, from a laptop (SB-2313).
#
#   scripts/alert-record.sh brief a-20261224-0802-3f1c   # investigation prompt
#   scripts/alert-record.sh show  a-20261224-0802-3f1c   # the record as JSON
#   scripts/alert-record.sh list  [--days 14]            # recent alerts
#
# Starts a short-lived pod from the agent image with the PVC mounted, runs
# `match-scraper-agent alert <args>` in it, prints the output and removes the
# pod. Read-only: the pod gets no secrets and mounts the volume read-only.
# Override the cluster with KUBE_CONTEXT, the namespace with NAMESPACE.
set -euo pipefail

if [[ $# -lt 1 ]]; then
  sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
fi

context="${KUBE_CONTEXT:-rancher-desktop}"
namespace="${NAMESPACE:-match-scraper}"
pod="alert-record-$(date +%s)-$RANDOM"

args_json=$(python3 -c 'import json,sys; print(json.dumps(["alert", *sys.argv[1:]]))' "$@")

overrides=$(cat <<JSON
{
  "spec": {
    "restartPolicy": "Never",
    "containers": [{
      "name": "alert-record",
      "image": "ghcr.io/silverbeer/match-scraper:latest",
      "imagePullPolicy": "IfNotPresent",
      "args": ${args_json},
      "volumeMounts": [{"name": "agent-state", "mountPath": "/data/agent-state", "readOnly": true}],
      "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"memory": "256Mi"}}
    }],
    "volumes": [{"name": "agent-state", "persistentVolumeClaim": {"claimName": "agent-state", "readOnly": true}}]
  }
}
JSON
)

exec kubectl --context "$context" -n "$namespace" run "$pod" \
  --image=ghcr.io/silverbeer/match-scraper:latest --restart=Never \
  --rm -i --quiet --overrides="$overrides"
