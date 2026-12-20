#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

MOD_ID="$(grep -E '^mod_id=' gradle.properties | head -n1 | cut -d= -f2- | tr -d '\r' | xargs || true)"
MOD_VERSION="$(grep -E '^mod_version=' gradle.properties | head -n1 | cut -d= -f2- | tr -d '\r' | xargs || true)"

if [[ -z "${MOD_ID}" ]]; then
  echo "ERROR: mod_id not found in gradle.properties" >&2
  exit 1
fi
if [[ -z "${MOD_VERSION}" ]]; then
  echo "ERROR: mod_version not found in gradle.properties" >&2
  exit 1
fi

echo "Building ${MOD_ID} 26.x artifacts for version ${MOD_VERSION}..."

./gradlew-26 --no-daemon --stacktrace -Pmod_version="${MOD_VERSION}" -Pomx_modern_26=true \
  :forge-26.1:build \
  :forge-26.2:build \
  :forge-26.3:build \
  :forge-26.4:build \
  :neoforge-26.1:build \
  :neoforge-26.2:build \
  :neoforge-26.3:build \
  :neoforge-26.4:build

rm -rf dist
mkdir -p dist

for p in forge-26.1/build/libs/*.jar forge-26.2/build/libs/*.jar forge-26.3/build/libs/*.jar forge-26.4/build/libs/*.jar neoforge-26.1/build/libs/*.jar neoforge-26.2/build/libs/*.jar neoforge-26.3/build/libs/*.jar neoforge-26.4/build/libs/*.jar; do
  [[ -e "${p}" ]] || continue
  b="$(basename "${p}")"
  # Exclude stale artifacts left by module renames as well as auxiliary jars.
  module="${p%%/build/libs/*}"
  if [[ "${b}" != "${MOD_ID}-${module}.x-${MOD_VERSION}.jar" ]]; then
    continue
  fi
  cp -f "${p}" dist/
done

EXPECTED=(
  "${MOD_ID}-forge-26.1.x-${MOD_VERSION}.jar"
  "${MOD_ID}-forge-26.2.x-${MOD_VERSION}.jar"
  "${MOD_ID}-forge-26.3.x-${MOD_VERSION}.jar"
  "${MOD_ID}-forge-26.4.x-${MOD_VERSION}.jar"
  "${MOD_ID}-neoforge-26.1.x-${MOD_VERSION}.jar"
  "${MOD_ID}-neoforge-26.2.x-${MOD_VERSION}.jar"
  "${MOD_ID}-neoforge-26.3.x-${MOD_VERSION}.jar"
  "${MOD_ID}-neoforge-26.4.x-${MOD_VERSION}.jar"
)

for f in "${EXPECTED[@]}"; do
  if [[ ! -f "dist/${f}" ]]; then
    echo "ERROR: expected jar not found: dist/${f}" >&2
    ls -la dist >&2 || true
    exit 1
  fi
done

(cd dist && sha256sum *.jar > SHA256SUMS.txt)
echo "Done. 26.x artifacts:"
ls -la dist
