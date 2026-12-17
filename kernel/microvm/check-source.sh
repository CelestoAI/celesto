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
# Only parse the signed payload. The WKD download supplies key material,
# while the pinned kernel.org autosigner fingerprint establishes trust.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch() {
    curl --fail --location --proto '=https' --silent --show-error --retry 2 --max-time 30 "$1"
}
fetch 'https://kernel.org/.well-known/openpgpkey/hu/ew8uiogxwri7d3fuioqgt7u1d5sngorx?l=autosigner' > "$tmp/key.gpg"
fetch "https://cdn.kernel.org/pub/linux/kernel/v${version%%.*}.x/sha256sums.asc" > "$tmp/sums.asc"
gpgv --keyring "$tmp/key.gpg" --status-fd 1 --output "$tmp/payload" "$tmp/sums.asc" > "$tmp/status"
signer=$(awk '$1 == "[GNUPG:]" && $2 == "VALIDSIG" {print $3}' "$tmp/status")
if [[ "$signer" != B8868C80BA62A1FFFAF5FDA9632D3A06589DA6B1 ]]; then
    echo "Unexpected kernel.org checksum signer" >&2
    exit 1
fi
published=$(awk -v name="$archive" '$2 == name {print $1}' "$tmp/payload")
if ! [[ "$published" =~ ^[a-f0-9]{64}$ ]] || [[ "$(cat linux.sha256)" != "$published  $archive" ]]; then
    echo "Expected the single published checksum for $archive in linux.sha256" >&2
    exit 1
fi
echo "Verified stable source pin for $archive"
