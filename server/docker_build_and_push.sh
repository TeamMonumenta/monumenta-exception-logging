#!/bin/bash
# Usage: ./docker_build_and_push.sh [tag]   (default: latest, which every deployment pulls;
# give another tag to try a build on one environment first)
set -euo pipefail
image=ghcr.io/teammonumenta/monumenta-automation/monumenta-exception-logger:${1:-latest}
docker build . -t "$image" && docker push "$image"
