#!/bin/bash
set -euo pipefail
out=${1:?output path}
header=${ADM_MXSML_INCLUDE:-}
if [[ -z $header ]]; then
    for path in /opt/maca/include /usr/local/maca/include /usr/include; do
        if [[ -r $path/mxsml/MxSmlExtension.h ]]; then
            header=$path
            break
        fi
    done
fi
if [[ -z $header ]]; then
    package_header=$(dpkg-query -S '*/mxsml/MxSmlExtension.h' 2>/dev/null | head -1 | cut -d' ' -f2- || true)
    if [[ -n $package_header ]]; then header=${package_header%/mxsml/MxSmlExtension.h}; fi
fi
library=${ADM_MXSML_LIB:-$(ldconfig -p | awk '/libmxsml\.so(\.2)? / && !found {print $NF; found=1}')}
[[ -r $header/mxsml/MxSmlExtension.h && -r $library ]]
c++ -std=c++17 -O2 -Wall -Wextra -I "$header" deploy/metax_probe.cpp "$library" -ldl -o "$out"
