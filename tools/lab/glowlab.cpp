// glowlab: run the airport glow's lattice shader (shaders/src/glow_lattice.hlsl) on WARP, Windows' software
// rasteriser (the CPU: no GPU is touched), as the add-on dispatches it in the sim, for tools/test_glow_lattice.py.
//
//   glowlab SCENE.bin SHADER.cso OUT.bin
//
// SCENE.bin: Header; 16 dwords (ModParams, b0 space50); 4800 bytes (MSFS's Global constants, b1 space0); nout x
//            (offset, bytes) (the debug buffer's ranges to write out); npatch x (offset, bytes, the bytes padded to
//            4): written into the debug buffer (zeros) before the dispatch.
// OUT.bin:   the ranges' bytes in order.
// The debug buffer (u0 space50) goes through a raw view in a descriptor table, which is bounds-checked (a load past
// its end reads 0, a store is dropped).

#include <d3d12.h>
#include <dxgi1_6.h>
#include <wrl/client.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <vector>

using Microsoft::WRL::ComPtr;

#define CHECK(x) do { HRESULT hr_ = (x); if (FAILED(hr_)) { fprintf(stderr, "%s failed: 0x%08lx (line %d)\n", #x, hr_, __LINE__); exit(1); } } while (0)

struct Header
{
    uint32_t magic;  // 'GLAB'
    uint32_t buffer_bytes, groups_x, groups_y, nout, npatch;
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
    CHECK(g_dev->GetDeviceRemovedReason());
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

static void uav_barrier(ID3D12Resource *r)
{
    D3D12_RESOURCE_BARRIER b = {};
    b.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
    b.UAV.pResource = r;
    g_list->ResourceBarrier(1, &b);
}

int main(int argc, char **argv)
{
    if (argc != 4)
    {
        fprintf(stderr, "usage: glowlab SCENE.bin SHADER.cso OUT.bin\n");
        return 2;
    }
    const std::vector<uint8_t> scene = read_file(argv[1]), cso = read_file(argv[2]);
    Header h;
    if (scene.size() < sizeof h)
    {
        fprintf(stderr, "scene too short\n");
        return 1;
    }
    memcpy(&h, scene.data(), sizeof h);
    if (h.magic != 0x42414C47 || h.buffer_bytes == 0 || h.buffer_bytes % 4 != 0)
    {
        fprintf(stderr, "not a glowlab scene\n");
        return 1;
    }
    size_t at = sizeof h;
    const auto take = [&](size_t bytes) {
        if (at + bytes > scene.size())
        {
            fprintf(stderr, "scene cut short at %zu\n", at);
            exit(1);
        }
        const uint8_t *p = scene.data() + at;
        at += bytes;
        return p;
    };
    uint32_t params[16];
    memcpy(params, take(64), 64);
    const uint8_t *global_bytes = take(4800);
    std::vector<std::pair<uint32_t, uint32_t>> outs(h.nout);
    uint64_t out_bytes = 0;
    for (auto &o : outs)
    {
        memcpy(&o.first, take(4), 4);
        memcpy(&o.second, take(4), 4);
        if (uint64_t(o.first) + o.second > h.buffer_bytes)
        {
            fprintf(stderr, "a range outside the buffer\n");
            return 1;
        }
        out_bytes += o.second;
    }

    // WARP only
    ComPtr<IDXGIFactory6> factory;
    CHECK(CreateDXGIFactory1(IID_PPV_ARGS(&factory)));
    ComPtr<IDXGIAdapter1> adapter;
    CHECK(factory->EnumWarpAdapter(IID_PPV_ARGS(&adapter)));
    DXGI_ADAPTER_DESC1 ad;
    adapter->GetDesc1(&ad);
    if ((ad.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) == 0)
    {
        fprintf(stderr, "the WARP adapter isn't a software adapter\n");
        return 3;
    }
    if (FAILED(D3D12CreateDevice(adapter.Get(), D3D_FEATURE_LEVEL_12_0, IID_PPV_ARGS(&g_dev))))
    {
        fprintf(stderr, "no D3D12 device on WARP\n");
        return 3;
    }
    D3D12_COMMAND_QUEUE_DESC qd = {};
    qd.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
    CHECK(g_dev->CreateCommandQueue(&qd, IID_PPV_ARGS(&g_queue)));
    CHECK(g_dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&g_alloc)));
    CHECK(g_dev->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, g_alloc.Get(), nullptr, IID_PPV_ARGS(&g_list)));
    CHECK(g_dev->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&g_fence)));
    g_event = CreateEventW(nullptr, FALSE, FALSE, nullptr);

    // the root signature: ModParams (b0 space50, 16 dwords), the debug buffer (u0 space50), Global (b1 space0)
    D3D12_ROOT_PARAMETER rp[3] = {};
    rp[0].ParameterType = D3D12_ROOT_PARAMETER_TYPE_32BIT_CONSTANTS;
    rp[0].Constants.ShaderRegister = 0;
    rp[0].Constants.RegisterSpace = 50;
    rp[0].Constants.Num32BitValues = 16;
    D3D12_DESCRIPTOR_RANGE uav_range = {};
    uav_range.RangeType = D3D12_DESCRIPTOR_RANGE_TYPE_UAV;
    uav_range.NumDescriptors = 1;
    uav_range.BaseShaderRegister = 0;
    uav_range.RegisterSpace = 50;
    rp[1].ParameterType = D3D12_ROOT_PARAMETER_TYPE_DESCRIPTOR_TABLE;
    rp[1].DescriptorTable.NumDescriptorRanges = 1;
    rp[1].DescriptorTable.pDescriptorRanges = &uav_range;
    rp[2].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
    rp[2].Descriptor.ShaderRegister = 1;
    rp[2].Descriptor.RegisterSpace = 0;
    D3D12_ROOT_SIGNATURE_DESC rsd = {};
    rsd.NumParameters = 3;
    rsd.pParameters = rp;
    ComPtr<ID3DBlob> blob, error;
    if (FAILED(D3D12SerializeRootSignature(&rsd, D3D_ROOT_SIGNATURE_VERSION_1_0, &blob, &error)))
    {
        fprintf(stderr, "root signature: %s\n", error ? static_cast<const char *>(error->GetBufferPointer()) : "?");
        return 1;
    }
    ComPtr<ID3D12RootSignature> root;
    CHECK(g_dev->CreateRootSignature(0, blob->GetBufferPointer(), blob->GetBufferSize(), IID_PPV_ARGS(&root)));
    D3D12_COMPUTE_PIPELINE_STATE_DESC pd = {};
    pd.pRootSignature = root.Get();
    pd.CS = { cso.data(), cso.size() };
    ComPtr<ID3D12PipelineState> pipeline;
    if (FAILED(g_dev->CreateComputePipelineState(&pd, IID_PPV_ARGS(&pipeline))))
    {
        fprintf(stderr, "WARP doesn't take the shader (its shader model?)\n");
        return 3;
    }

    ComPtr<ID3D12Resource> buffer = make_buffer(D3D12_HEAP_TYPE_DEFAULT, h.buffer_bytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS,
                                                D3D12_RESOURCE_STATE_COPY_DEST);
    {
        // (a committed buffer's contents aren't promised to be zero: clear it)
        const uint32_t chunk = 1 << 20;
        ComPtr<ID3D12Resource> zeros = make_buffer(D3D12_HEAP_TYPE_UPLOAD, chunk, D3D12_RESOURCE_FLAG_NONE,
                                                   D3D12_RESOURCE_STATE_GENERIC_READ);
        void *p = nullptr;
        CHECK(zeros->Map(0, nullptr, &p));
        memset(p, 0, chunk);
        zeros->Unmap(0, nullptr);
        for (uint64_t o = 0; o < h.buffer_bytes; o += chunk)
            g_list->CopyBufferRegion(buffer.Get(), o, zeros.Get(), 0, h.buffer_bytes - o < chunk ? h.buffer_bytes - o : chunk);
        submit_and_wait();
    }
    ComPtr<ID3D12DescriptorHeap> heap;
    {
        D3D12_DESCRIPTOR_HEAP_DESC hd = {};
        hd.Type = D3D12_DESCRIPTOR_HEAP_TYPE_CBV_SRV_UAV;
        hd.NumDescriptors = 1;
        hd.Flags = D3D12_DESCRIPTOR_HEAP_FLAG_SHADER_VISIBLE;
        CHECK(g_dev->CreateDescriptorHeap(&hd, IID_PPV_ARGS(&heap)));
        D3D12_UNORDERED_ACCESS_VIEW_DESC ud = {};
        ud.Format = DXGI_FORMAT_R32_TYPELESS;
        ud.ViewDimension = D3D12_UAV_DIMENSION_BUFFER;
        ud.Buffer.FirstElement = 0;
        ud.Buffer.NumElements = UINT(h.buffer_bytes / 4);
        ud.Buffer.Flags = D3D12_BUFFER_UAV_FLAG_RAW;
        g_dev->CreateUnorderedAccessView(buffer.Get(), nullptr, &ud, heap->GetCPUDescriptorHandleForHeapStart());
    }
    ComPtr<ID3D12Resource> readback = make_buffer(D3D12_HEAP_TYPE_READBACK, out_bytes, D3D12_RESOURCE_FLAG_NONE,
                                                  D3D12_RESOURCE_STATE_COPY_DEST);
    ComPtr<ID3D12Resource> global = make_buffer(D3D12_HEAP_TYPE_UPLOAD, 4864, D3D12_RESOURCE_FLAG_NONE,
                                                D3D12_RESOURCE_STATE_GENERIC_READ);
    void *p = nullptr;
    CHECK(global->Map(0, nullptr, &p));
    memcpy(p, global_bytes, 4800);
    global->Unmap(0, nullptr);
    std::vector<ComPtr<ID3D12Resource>> uploads;
    for (uint32_t i = 0; i < h.npatch; ++i)
    {
        uint32_t offset, bytes;
        memcpy(&offset, take(4), 4);
        memcpy(&bytes, take(4), 4);
        const uint8_t *data = take((size_t(bytes) + 3) & ~size_t(3));
        if (bytes == 0 || uint64_t(offset) + bytes > h.buffer_bytes)
        {
            fprintf(stderr, "patch outside the buffer\n");
            return 1;
        }
        ComPtr<ID3D12Resource> up = make_buffer(D3D12_HEAP_TYPE_UPLOAD, bytes, D3D12_RESOURCE_FLAG_NONE,
                                                D3D12_RESOURCE_STATE_GENERIC_READ);
        CHECK(up->Map(0, nullptr, &p));
        memcpy(p, data, bytes);
        up->Unmap(0, nullptr);
        g_list->CopyBufferRegion(buffer.Get(), offset, up.Get(), 0, bytes);
        uploads.push_back(up);
    }
    barrier(buffer.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
    g_list->SetComputeRootSignature(root.Get());
    g_list->SetPipelineState(pipeline.Get());
    g_list->SetComputeRoot32BitConstants(0, 16, params, 0);
    ID3D12DescriptorHeap *heaps[] = { heap.Get() };
    g_list->SetDescriptorHeaps(1, heaps);
    g_list->SetComputeRootDescriptorTable(1, heap->GetGPUDescriptorHandleForHeapStart());
    g_list->SetComputeRootConstantBufferView(2, global->GetGPUVirtualAddress());
    g_list->Dispatch(h.groups_x, h.groups_y, 1);
    barrier(buffer.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
    uint64_t o = 0;
    for (const auto &r : outs)
    {
        g_list->CopyBufferRegion(readback.Get(), o, buffer.Get(), r.first, r.second);
        o += r.second;
    }
    submit_and_wait();
    D3D12_RANGE range = { 0, size_t(out_bytes) };
    CHECK(readback->Map(0, &range, &p));
    std::ofstream out(argv[3], std::ios::binary);
    out.write(static_cast<const char *>(p), std::streamsize(out_bytes));
    readback->Unmap(0, nullptr);
    if (!out)
    {
        fprintf(stderr, "can't write %s\n", argv[3]);
        return 1;
    }
    return 0;
}
