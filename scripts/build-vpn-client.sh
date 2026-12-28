#!/usr/bin/env bash
# Build the WireGuard client that Pilot runs for a server on a VPN.
set -euo pipefail

cd "$(dirname "$0")/../vpn-client"
for arch in "${@:-$(go env GOARCH)}"; do
    CGO_ENABLED=0 GOOS=linux GOARCH="$arch" go build -trimpath -ldflags="-s -w" -o "dist/pilot-vpn-linux-$arch" .
done
