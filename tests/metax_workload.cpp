// Short, bounded validation workload for an otherwise idle device.
#include <mcr/mc_runtime.h>
#ifdef ADM_TEST_MCBLAS
#include <mcblas/mcblas.h>
#endif
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <thread>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    const int device = std::atoi(argv[1]);
    const bool active = argv[2][0] == '1';
    void *memory = nullptr;
    constexpr size_t size = 16 * 1024 * 1024;
    if (mcSetDevice(device) || mcMalloc(&memory, size) || mcMemset(memory, 1, size) || mcDeviceSynchronize()) return 3;
#ifdef ADM_TEST_MCBLAS
    mcblasHandle_t handle{};
    constexpr int n = 1024;
    const float alpha = 1, beta = 0;
    auto *a = static_cast<float *>(memory);
    auto *b = a + n * n;
    auto *c = b + n * n;
    if (active && mcblasCreate(&handle)) return 5;
#endif
    std::printf("PID=%ld allocation=%zu active=%d\n", long(getpid()), size, int(active));
    std::fflush(stdout);
    for (int tick = 0; tick < 60; ++tick) {
        if (active) {
#ifdef ADM_TEST_MCBLAS
            for (int multiply = 0; multiply < 9; ++multiply) {
                if (mcblasSgemm(handle, MCBLAS_OP_N, MCBLAS_OP_N, n, n, n,
                                &alpha, a, n, b, n, &beta, c, n)) return 6;
            }
#else
            if (mcMemset(memory, tick, size)) return 4;
#endif
            if (mcDeviceSynchronize()) return 4;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(80));
    }
#ifdef ADM_TEST_MCBLAS
    if (active) mcblasDestroy(handle);
#endif
    return mcFree(memory);
}
