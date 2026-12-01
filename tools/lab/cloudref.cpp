// cloudref: run the clouds' Monte Carlo reference (tools/lab/cloud_ref.hlsl) on the local GPU.
//
//   cloudref SCENE.bin SHADER.cso OUT.bin
//
// tools/cloud_ref.py writes SCENE.bin and reads OUT.bin:
//   SCENE.bin: Header, then nbuf (bytes, stride) pairs, the Scene cbuffer (cb_bytes), the nbuf input
//              buffers (t0..), in that order.
//   OUT.bin:   the two accumulators (u0, u1), width x height float4 each.
//
// Each pass over the image runs as bands of `band` rows, one submission each, so that no single
// dispatch runs long enough for Windows to reset the GPU (TDR).

#include <d3d12.h>
#include <dxgi1_6.h>
#include <wrl/client.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>

using Microsoft::WRL::ComPtr;

#define CHECK(x) do { HRESULT hr_ = (x); if (FAILED(hr_)) { fprintf(stderr, "%s failed: 0x%08lx (line %d)\n", #x, hr_, __LINE__); exit(1); } } while (0)

struct Header
{
    uint32_t magic;    // 'CREF'
    uint32_t version;  // 1
    uint32_t width, height, spp, band;
    uint32_t cb_bytes, nbuf;
};

struct BufInfo
{
    uint32_t bytes, stride;
};

static std::vector<uint8_t> read_file(const char *path)
{
    std::ifstream f(path, std::ios::binary);
    if (!f)
    {
        fprintf(stderr, "can't read %s\n", path);
        exit(1);
    }
    return { std::istreambuf_iterator<char>(f), std::istreambuf_iterator<char>() };
}

static ComPtr<ID3D12Device> g_dev;
static ComPtr<ID3D12CommandQueue> g_queue;
static ComPtr<ID3D12CommandAllocator> g_alloc;
static ComPtr<ID3D12GraphicsCommandList> g_list;
static ComPtr<ID3D12Fence> g_fence;
static HANDLE g_event;
static uint64_t g_fence_value;

static ComPtr<ID3D12Resource> make_buffer(D3D12_HEAP_TYPE heap, uint64_t bytes, D3D12_RESOURCE_FLAGS flags,
                                          D3D12_RESOURCE_STATES state)
{
    D3D12_HEAP_PROPERTIES hp = {};
    hp.Type = heap;
    D3D12_RESOURCE_DESC rd = {};
    rd.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    rd.Width = bytes < 256 ? 256 : bytes;
    rd.Height = 1;
    rd.DepthOrArraySize = 1;
    rd.MipLevels = 1;
    rd.SampleDesc.Count = 1;
    rd.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    rd.Flags = flags;
    ComPtr<ID3D12Resource> r;
    CHECK(g_dev->CreateCommittedResource(&hp, D3D12_HEAP_FLAG_NONE, &rd, state, nullptr, IID_PPV_ARGS(&r)));
    return r;
}

static void submit_and_wait()
{
    CHECK(g_list->Close());
    ID3D12CommandList *lists[] = { g_list.Get() };
    g_queue->ExecuteCommandLists(1, lists);
    CHECK(g_queue->Signal(g_fence.Get(), ++g_fence_value));
    if (g_fence->GetCompletedValue() < g_fence_value)
    {
        CHECK(g_fence->SetEventOnCompletion(g_fence_value, g_event));
        WaitForSingleObject(g_event, INFINITE);
    }
    HRESULT removed = g_dev->GetDeviceRemovedReason();
    if (FAILED(removed))
    {
        fprintf(stderr, "the GPU device was removed (0x%08lx): a dispatch ran too long (TDR)? Use a smaller band.\n",
                removed);
        exit(1);
    }
    CHECK(g_alloc->Reset());
    CHECK(g_list->Reset(g_alloc.Get(), nullptr));
}

static void barrier(ID3D12Resource *r, D3D12_RESOURCE_STATES from, D3D12_RESOURCE_STATES to)
{
    D3D12_RESOURCE_BARRIER b = {};
    b.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
    b.Transition.pResource = r;
    b.Transition.Subresource = D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES;
    b.Transition.StateBefore = from;
    b.Transition.StateAfter = to;
    g_list->ResourceBarrier(1, &b);
}

int main(int argc, char **argv)
{
    if (argc != 4)
    {
        fprintf(stderr, "usage: cloudref SCENE.bin SHADER.cso OUT.bin\n");
        return 2;
    }
    std::vector<uint8_t> scene = read_file(argv[1]), cso = read_file(argv[2]);
    Header h;
    if (scene.size() < sizeof h)
    {
        fprintf(stderr, "scene too short\n");
        return 1;
    }
    memcpy(&h, scene.data(), sizeof h);
    if (h.magic != 0x46455243 || h.version != 1 || h.nbuf != 3)
    {
        fprintf(stderr, "not a version-1 scene with 3 buffers\n");
        return 1;
    }
    std::vector<BufInfo> info(h.nbuf);
    memcpy(info.data(), scene.data() + sizeof h, sizeof(BufInfo) * h.nbuf);
    size_t at = sizeof h + sizeof(BufInfo) * h.nbuf;
    const uint8_t *cb = scene.data() + at;
    at += h.cb_bytes;
    std::vector<const uint8_t *> data(h.nbuf);
    for (uint32_t i = 0; i < h.nbuf; i++)
    {
        data[i] = scene.data() + at;
        at += info[i].bytes;
    }
    if (at > scene.size())
    {
        fprintf(stderr, "scene truncated\n");
        return 1;
    }

    // ---- device: the high-performance adapter
    ComPtr<IDXGIFactory6> factory;
    CHECK(CreateDXGIFactory2(0, IID_PPV_ARGS(&factory)));
    ComPtr<IDXGIAdapter1> adapter;
    CHECK(factory->EnumAdapterByGpuPreference(0, DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE, IID_PPV_ARGS(&adapter)));
    DXGI_ADAPTER_DESC1 ad;
    adapter->GetDesc1(&ad);
    CHECK(D3D12CreateDevice(adapter.Get(), D3D_FEATURE_LEVEL_12_0, IID_PPV_ARGS(&g_dev)));
    printf("GPU: %ls\n", ad.Description);

    D3D12_COMMAND_QUEUE_DESC qd = {};
    qd.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
    CHECK(g_dev->CreateCommandQueue(&qd, IID_PPV_ARGS(&g_queue)));
    CHECK(g_dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&g_alloc)));
    CHECK(g_dev->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, g_alloc.Get(), nullptr, IID_PPV_ARGS(&g_list)));
    CHECK(g_dev->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&g_fence)));
    g_event = CreateEventW(nullptr, FALSE, FALSE, nullptr);

    // ---- pipeline (the root signature is in the shader)
    ComPtr<ID3D12RootSignature> rs;
    CHECK(g_dev->CreateRootSignature(0, cso.data(), cso.size(), IID_PPV_ARGS(&rs)));
    D3D12_COMPUTE_PIPELINE_STATE_DESC pd = {};
    pd.pRootSignature = rs.Get();
    pd.CS = { cso.data(), cso.size() };
    ComPtr<ID3D12PipelineState> pso;
    CHECK(g_dev->CreateComputePipelineState(&pd, IID_PPV_ARGS(&pso)));

    // ---- buffers
    uint64_t cb_size = (h.cb_bytes + 255) & ~255ull;
    ComPtr<ID3D12Resource> cbuf = make_buffer(D3D12_HEAP_TYPE_UPLOAD, cb_size, D3D12_RESOURCE_FLAG_NONE,
                                              D3D12_RESOURCE_STATE_GENERIC_READ);
    void *p;
    CHECK(cbuf->Map(0, nullptr, &p));
    memset(p, 0, cb_size);
    memcpy(p, cb, h.cb_bytes);
    cbuf->Unmap(0, nullptr);

    std::vector<ComPtr<ID3D12Resource>> inputs(h.nbuf), staging(h.nbuf);
    for (uint32_t i = 0; i < h.nbuf; i++)
    {
        inputs[i] = make_buffer(D3D12_HEAP_TYPE_DEFAULT, info[i].bytes, D3D12_RESOURCE_FLAG_NONE,
                                D3D12_RESOURCE_STATE_COMMON);
        staging[i] = make_buffer(D3D12_HEAP_TYPE_UPLOAD, info[i].bytes, D3D12_RESOURCE_FLAG_NONE,
                                 D3D12_RESOURCE_STATE_GENERIC_READ);
        CHECK(staging[i]->Map(0, nullptr, &p));
        memcpy(p, data[i], info[i].bytes);
        staging[i]->Unmap(0, nullptr);
        g_list->CopyBufferRegion(inputs[i].Get(), 0, staging[i].Get(), 0, info[i].bytes);
        barrier(inputs[i].Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_NON_PIXEL_SHADER_RESOURCE);
    }
    const uint64_t pixels = uint64_t(h.width) * h.height, acc_bytes = pixels * 16;
    ComPtr<ID3D12Resource> acc[2], zeros = make_buffer(D3D12_HEAP_TYPE_UPLOAD, acc_bytes, D3D12_RESOURCE_FLAG_NONE,
                                                       D3D12_RESOURCE_STATE_GENERIC_READ);
    CHECK(zeros->Map(0, nullptr, &p));
    memset(p, 0, acc_bytes);
    zeros->Unmap(0, nullptr);
    for (auto &a : acc)
    {
        a = make_buffer(D3D12_HEAP_TYPE_DEFAULT, acc_bytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS,
                        D3D12_RESOURCE_STATE_COMMON);
        g_list->CopyBufferRegion(a.Get(), 0, zeros.Get(), 0, acc_bytes);
        barrier(a.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
    }
    submit_and_wait();

    // ---- the passes
    const uint32_t band = h.band ? h.band : h.height;
    const auto t0 = std::chrono::steady_clock::now();
    uint32_t reported = 0;
    for (uint32_t s = 0; s < h.spp; s++)
    {
        for (uint32_t row = 0; row < h.height; row += band)
        {
            g_list->SetPipelineState(pso.Get());
            g_list->SetComputeRootSignature(rs.Get());
            g_list->SetComputeRootConstantBufferView(0, cbuf->GetGPUVirtualAddress());
            uint32_t frame[4] = { s, row, 0, 0 };
            g_list->SetComputeRoot32BitConstants(1, 4, frame, 0);
            for (uint32_t i = 0; i < h.nbuf; i++)
                g_list->SetComputeRootShaderResourceView(2 + i, inputs[i]->GetGPUVirtualAddress());
            g_list->SetComputeRootUnorderedAccessView(5, acc[0]->GetGPUVirtualAddress());
            g_list->SetComputeRootUnorderedAccessView(6, acc[1]->GetGPUVirtualAddress());
            uint32_t rows = row + band > h.height ? h.height - row : band;
            g_list->Dispatch((h.width + 7) / 8, (rows + 7) / 8, 1);
            submit_and_wait();
        }
        uint32_t pct = (s + 1) * 10 / h.spp;
        if (pct > reported)
        {
            reported = pct;
            double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            printf("  %u / %u samples, %.1f s\n", s + 1, h.spp, secs);
            fflush(stdout);
        }
    }

    // ---- read back
    ComPtr<ID3D12Resource> rb = make_buffer(D3D12_HEAP_TYPE_READBACK, 2 * acc_bytes, D3D12_RESOURCE_FLAG_NONE,
                                            D3D12_RESOURCE_STATE_COPY_DEST);
    for (int i = 0; i < 2; i++)
    {
        barrier(acc[i].Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
        g_list->CopyBufferRegion(rb.Get(), i * acc_bytes, acc[i].Get(), 0, acc_bytes);
    }
    submit_and_wait();
    D3D12_RANGE range = { 0, size_t(2 * acc_bytes) };
    CHECK(rb->Map(0, &range, &p));
    std::ofstream out(argv[3], std::ios::binary);
    out.write(static_cast<const char *>(p), std::streamsize(2 * acc_bytes));
    rb->Unmap(0, nullptr);
    if (!out)
    {
        fprintf(stderr, "can't write %s\n", argv[3]);
        return 1;
    }
    double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    printf("done: %u x %u, %u samples per pixel, %.1f s\n", h.width, h.height, h.spp, secs);
    return 0;
}
