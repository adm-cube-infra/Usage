"""Short one-block workload on a designated idle NVIDIA GPU."""
import ctypes as c
import os
import sys
import time

PTX = b"""
.version 7.0
.target sm_75
.address_size 64
.visible .entry observe() {
    .reg .pred %p;
    .reg .b64 %start, %current, %delta;
    mov.u64 %start, %clock64;
again:
    mov.u64 %current, %clock64;
    sub.u64 %delta, %current, %start;
    setp.lt.u64 %p, %delta, 2000000;
    @%p bra again;
    ret;
}
"""


def main():
    driver = c.CDLL("libcuda.so.1")

    def call(name, *args):
        rc = getattr(driver, name)(*args)
        if rc:
            raise RuntimeError(f"{name} returned {rc}")

    device, context, memory = c.c_int(), c.c_void_p(), c.c_uint64()
    call("cuInit", 0)
    call("cuDeviceGet", c.byref(device), int(sys.argv[1]))
    call("cuCtxCreate_v2", c.byref(context), 0, device)
    call("cuMemAlloc_v2", c.byref(memory), c.c_size_t(16 * 1024 * 1024))
    call("cuMemsetD8_v2", memory, 0, c.c_size_t(16 * 1024 * 1024))
    active = sys.argv[2] == "1"
    module, function = c.c_void_p(), c.c_void_p()
    if active:
        call("cuModuleLoadData", c.byref(module), c.c_char_p(PTX))
        call("cuModuleGetFunction", c.byref(function), module, c.c_char_p(b"observe"))
    print(f"PID={os.getpid()} allocation={16 * 1024 * 1024} active={int(active)}", flush=True)
    for _ in range(55):
        if active:
            call("cuLaunchKernel", function, 1, 1, 1, 32, 1, 1, 0, None, None, None)
            call("cuCtxSynchronize")
        time.sleep(0.085)
    call("cuMemFree_v2", memory)
    call("cuCtxDestroy_v2", context)


if __name__ == "__main__":
    main()
