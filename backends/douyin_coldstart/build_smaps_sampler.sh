#!/bin/bash
# 构建设备端静态 smaps_sampler（aarch64），产物放到本目录
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
CC=${CC:-aarch64-linux-gnu-gcc}
"$CC" -static -O2 -Wall -o "$HERE/smaps_sampler" "$HERE/smaps_sampler.c"
ls -l "$HERE/smaps_sampler"
