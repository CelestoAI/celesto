#!/usr/bin/env bash
# Verify the source pair without updating it or publishing artifacts.
set -euo pipefail
cd "$(dirname "$0")"
version=$(cat linux.version)
latest=$(curl --fail --silent --show-error --retry 2 --max-time 30 https://www.kernel.org/releases.json | jq -er '.latest_stable.version')
if [[ "$version" != "$latest" ]]; then
    echo "Expected kernel.org stable $latest, found $version. Follow the source upgrade guide in kernel/microvm/README.md." >&2
    exit 1
fi
[[ "$version" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]
archive="linux-$version.tar.xz"
published=$(curl --fail --silent --show-error --retry 2 --max-time 30 \
    "https://cdn.kernel.org/pub/linux/kernel/v${version%%.*}.x/sha256sums.asc" |
    awk -v name="$archive" '$2 == name {print $1}')
if ! [[ "$published" =~ ^[a-f0-9]{64}$ ]] || [[ "$(cat linux.sha256)" != "$published  $archive" ]]; then
    echo "Expected the single published checksum for $archive in linux.sha256" >&2
    exit 1
fi
echo "Verified stable source pin for $archive"
