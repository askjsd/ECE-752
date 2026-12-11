#!/usr/bin/env bash
# Build and run the set-dueling unit test against a configured ChampSim build
# (for its headers and fmt), e.g. one made from champsim_config_duel.json.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
build="${1:-$HOME/champsim-duel}"
inc="$build/vcpkg_installed/x64-linux/include"
lib="$build/vcpkg_installed/x64-linux/lib"
[[ -d "$inc" ]] || { echo "no vcpkg headers under $build; pass a ChampSim build directory" >&2; exit 1; }
out="$(mktemp -d)"
g++ -std=c++20 -O1 -Wall -Wextra -I"$build/inc" -I"$inc" "$here/test_set_duel.cc" -L"$lib" -lfmt -o "$out/test_set_duel"
"$out/test_set_duel"
rm -rf "$out"
