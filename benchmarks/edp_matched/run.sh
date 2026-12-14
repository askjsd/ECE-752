#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")" && pwd)
export PYTHONDONTWRITEBYTECODE=1
case ${1:-verify} in
 verify)
   cd "$root"
   sha256sum -c --quiet SHA256SUMS
   python3 bench.py verify
   python3 verify_restart.py
   ;;
 build)
   : "${DEPS:?point DEPS at the prepared vcpkg_installed directory}"
   deps=$(realpath "$DEPS")
   mkdir "${2:?new destination required}"; cd "$2"
   python3 "$root/export_source.py" source
   cmp "$root/champsim_config_duel.json" source/champsim/champsim_config_duel.json
   (cd source; patch -p1 <"$root/clock.patch")
   test "$(git hash-object --no-filters source/champsim/source-linux/src/ooo_cpu.cc)" = "134e3de58d419bfb230f11dd0916cafbe8bd33c2"
   cp -R source/champsim/source-linux build
   cp -R "$deps" build/vcpkg_installed
   cp -R source/champsim/modules build/knobbed_modules
   (cd build; python3 config.sh --module-dir "$PWD/knobbed_modules" "$PWD/../source/champsim/champsim_config_duel.json"
    make -j"${JOBS:-4}" CXXFLAGS=-O1)
   cp build/bin/champsim_duel upstream
   (cd source; patch -p1 <"$root/region.patch"; patch -p1 <"$root/prefix.patch")
   cp source/champsim/modules/prefetcher/edp/edp.cc build/knobbed_modules/prefetcher/edp/
   cp source/champsim/source-linux/src/ooo_cpu.cc build/src/
   (cd build; make -j"${JOBS:-4}" CXXFLAGS=-O1)
   cp build/bin/champsim_duel prototype
   sha256sum upstream prototype
   echo "e222c2514b8cc5bb1c51376fe4b5770b4f738f61" >clock-revision.txt
   ;;
 gate|replay|fresh|dvfs)
   export LD_LIBRARY_PATH="$(realpath "$2")/build/vcpkg_installed/x64-linux/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
   python3 "$root/bench.py" "$1" "$2" "${3:?new destination required}"
   ;;
 restart)
   export LD_LIBRARY_PATH="$(realpath "$2")/build/vcpkg_installed/x64-linux/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
   shift
   python3 "$root/restart.py" "$@"
   ;;
 *) echo 'Usage: bash run.sh verify | build NEWBUILD | gate|replay|fresh|dvfs|restart BUILD NEWOUTPUT' >&2; exit 2;;
esac
