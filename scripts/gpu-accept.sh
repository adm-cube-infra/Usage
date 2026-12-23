#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
device=${1:-0}
[[ $device =~ ^[0-9]+$ ]]
sandbox=$(mktemp -d /tmp/adm-gpu-test.XXXXXXXX)
trap 'rm -rf -- "$sandbox"' EXIT
case "$(hostnamectl --static)" in
    ADM-Server-1)
        vendor=nvidia
        [ "$(nvidia-smi -i "$device" --query-gpu=utilization.gpu,memory.used --format=csv,noheader,nounits | tr -d ' ')" = '0,0' ]
        [ -z "$(nvidia-smi -i "$device" --query-compute-apps=pid --format=csv,noheader,nounits)" ]
        workload=(python3 tests/nvidia_workload.py)
        ;;
    ADM-Server-2)
        vendor=metax
        mx-smi --show-process | grep -q 'no process found'
        header=${ADM_MACA_INCLUDE:-/opt/maca/include}
        lib=${ADM_MACA_LIBDIR:-/opt/maca/lib}
        compile_options=()
        libs=(-lmcruntime)
        if [[ ${ADM_METAX_BLAS:-0} == 1 ]]; then
            compile_options+=(-DADM_TEST_MCBLAS)
            libs+=(-lmcblas)
        fi
        c++ -std=c++17 -O2 "${compile_options[@]}" -I "$header" tests/metax_workload.cpp \
            -L "$lib" -Wl,-rpath,"$lib" "${libs[@]}" -o "$sandbox/load"
        if ! mx-smi --show-process | grep -q 'no process found'; then exit 1; fi
        workload=("$sandbox/load")
        ;;
    *) exit 2 ;;
esac
timeout 9 "${workload[@]}" "$device" 0 >"$sandbox/idle" &
idle_process=$!
timeout 9 "${workload[@]}" "$device" 1 >"$sandbox/active" &
active_process=$!
for attempt in {1..20}; do
    [[ -s $sandbox/idle && -s $sandbox/active ]] && break
    sleep 0.15
done
head -n 1 -q "$sandbox/idle" "$sandbox/active"
first=$(sed -n 's/^PID=\([0-9]*\).*/\1/p' "$sandbox/idle" | head -1)
second=$(sed -n 's/^PID=\([0-9]*\).*/\1/p' "$sandbox/active" | head -1)
[[ -n $first && -n $second ]]
python3 tests/observe_gpu.py "$vendor" "$first" "$second"
wait "$idle_process" "$active_process"
