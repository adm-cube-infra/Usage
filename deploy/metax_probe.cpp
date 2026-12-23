// Build against the SDK already installed on the host. No vendor declarations are duplicated.
#include <mxsml/MxSml.h>
#include <mxsml/MxSmlExtension.h>
#include <algorithm>
#include <cstdio>
#include <cstring>
#include <dlfcn.h>
#include <signal.h>
#include <sys/prctl.h>
#include <unistd.h>
#include <vector>

static void clean(char *value) {
    for (; *value; ++value) {
        if (*value == '\n' || *value == '\r' || *value == '\t') *value = ' ';
    }
}

static long long reserved_vram(unsigned index) {
    // Older driver libraries can lack the optional entry point entirely.
    using QueryReservedMemory = mxSmlReturn_t (*)(unsigned int, unsigned int *);
    static const auto query_reserved = reinterpret_cast<QueryReservedMemory>(
        dlsym(RTLD_DEFAULT, "mxSmlGetDriverReservedMemory"));
    unsigned int kib = 0;
    return query_reserved && query_reserved(index, &kib) == MXSML_Success
        ? static_cast<long long>(kib) * 1024 : -1;
}

static void query() {
    unsigned count = 0;
    const auto enumeration = mxSmlExDeviceGetCount(&count);
    char driver[96]{};
    mxSmlExSystemGetDriverVersion(driver, sizeof(driver) - 1);
    clean(driver);
    std::printf("V\t%u\t%s\t%u\n", enumeration, driver, count);
    if (enumeration != MXSMLEX_SUCCESS || count > 256) return;
    for (unsigned i = 0; i < count; ++i) {
        mxsmlExDevice_t device{};
        const auto handle = mxSmlExGetDeviceHandleByIndex(i, &device);
        if (handle != MXSMLEX_SUCCESS) {
            std::printf("E\t%u\t%u\n", i, handle);
            continue;
        }
        char name[96]{}, uuid[96]{};
        mxSmlExDeviceGetName(device, name, sizeof(name) - 1);
        mxSmlExDeviceGetUUID(device, uuid, sizeof(uuid) - 1);
        clean(name);
        clean(uuid);
        mxSmlExPciInfo_t pci{};
        mxsmlExMemory_t memory{};
        const auto bus = mxSmlExDeviceGetPciInfo(device, &pci);
        const auto mem = mxSmlExDeviceGetMemoryInfo(device, &memory);
        int usage = -1;
        // Read the same Xcore engine as mx-smi --show-usage.
        const auto busy = mxSmlGetDeviceIpUsage(i, MXSML_Usage_Xcore, &usage);
        std::vector<mxsmlExProcessInfo_t> processes(64);
        unsigned size = processes.size();
        auto status = mxSmlExDeviceGetComputeRunningProcesses(device, &size, processes.data());
        if (status == MXSMLEX_ERROR_INSUFFICIENT_SIZE && size <= 16384) {
            processes.resize(std::max(size + 16, 128u));
            size = processes.size();
            status = mxSmlExDeviceGetComputeRunningProcesses(device, &size, processes.data());
        }
        const auto total = mem == MXSMLEX_SUCCESS ? static_cast<long long>(memory.total) : -1;
        const auto used = mem == MXSMLEX_SUCCESS ? static_cast<long long>(memory.used) : -1;
        std::printf("D\t%u\t%s\t%s\t%s\t%lld\t%lld\t%d\t%u\t%u\t%u\t%lld\n",
                    i, uuid, name, bus == MXSMLEX_SUCCESS ? pci.busId : "", total, used,
                    busy == MXSML_Success ? usage : -1, status, mem, busy,
                    mem == MXSMLEX_SUCCESS ? reserved_vram(i) : -1);
        if (status != MXSMLEX_SUCCESS || size > processes.size()) continue;
        for (unsigned j = 0; j < size; ++j) {
            const auto &p = processes[j];
            std::printf("P\t%u\t%u\t%llu\n", i, p.pid, p.usedGpuMemory);
        }
    }
}

int main() {
    const pid_t parent = getppid();
    if (parent == 1 || prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent) return 3;
    const auto rc = mxSmlExInit();
    if (rc != MXSMLEX_SUCCESS) {
        std::fprintf(stderr, "MXSML initialization status %u\n", rc);
        return 2;
    }
    char line[16];
    while (std::fgets(line, sizeof(line), stdin)) {
        query();
        std::puts(".");
        if (std::fflush(stdout)) break;
    }
    mxSmlExShutdown();
    return 0;
}
