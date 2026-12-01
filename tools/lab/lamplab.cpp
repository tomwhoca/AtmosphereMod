// lamplab: run the aircraft lights' tracer (shaders/src/lamp_shadows.hlsl) on the local GPU against a scene of
// triangles, as the add-on dispatches it in the sim, for tools/test_own_lights.py.
//
//   lamplab SCENE.bin SHADER.cso OUT.bin
//
// SCENE.bin: Header; ntri x 9 floats (the triangles' corners, each part's in its own space); ninst x 4 dwords (the
//            parts: its first triangle, its triangle count, its instance id, its instance mask: a BLAS and a TLAS
//            instance each); nout x (offset, bytes) (the debug buffer's ranges to write out after each step); then
//            nstep steps, each: ninst x 12 floats (the parts' object-to-world matrices, 3 x 4 by rows: the TLAS is
//            built anew), 16 dwords (ModParams, b0 space50), 4800 bytes (MSFS's Global constants, b0 space0), a patch
//            count, and per patch (offset, bytes, the bytes padded to 4): written into the debug buffer before the
//            step's dispatch.
// OUT.bin:   per step, the ranges' bytes in order.
// The debug buffer (u0 space50) starts as zeros and keeps its contents between the steps; the TLAS is t0 space50.
// The debug buffer goes through a raw view in a descriptor table, which D3D12 bounds-checks (a load past its end
// reads 0, a store is dropped): a root UAV isn't checked, and a shader's address past its end faulted the GPU and
// took the display down (1 Dec 2026). The sim binds it as a root UAV: a test sees such a bug as missing data.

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
    uint32_t magic;    // 'LLAB'
    uint32_t version;  // 2
    uint32_t buffer_bytes, groups, ntri, nout, nstep, ninst;
};

struct Part
{
    uint32_t first, count, id, mask;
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

static ComPtr<ID3D12Device5> g_dev;
static ComPtr<ID3D12CommandQueue> g_queue;
static ComPtr<ID3D12CommandAllocator> g_alloc;
static ComPtr<ID3D12GraphicsCommandList4> g_list;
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
        fprintf(stderr, "usage: lamplab SCENE.bin SHADER.cso OUT.bin\n");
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
    if (h.magic != 0x42414C4C || h.version != 2)
    {
        fprintf(stderr, "not a lamplab scene\n");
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
    const uint8_t *triangles = take(size_t(h.ntri) * 36);
    std::vector<Part> parts(h.ninst);
    for (auto &part : parts)
    {
        memcpy(&part, take(sizeof part), sizeof part);
        if (part.count == 0 || uint64_t(part.first) + part.count > h.ntri)
        {
            fprintf(stderr, "a part outside the triangles\n");
            return 1;
        }
    }
    std::vector<std::pair<uint32_t, uint32_t>> outs(h.nout);
    for (auto &o : outs)
    {
        memcpy(&o.first, take(4), 4);
        memcpy(&o.second, take(4), 4);
    }

    // the first hardware adapter with inline ray tracing
    ComPtr<IDXGIFactory6> factory;
    CHECK(CreateDXGIFactory1(IID_PPV_ARGS(&factory)));
    ComPtr<IDXGIAdapter1> adapter;
    for (UINT i = 0; factory->EnumAdapterByGpuPreference(i, DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE,
                                                         IID_PPV_ARGS(&adapter)) != DXGI_ERROR_NOT_FOUND; ++i)
    {
        DXGI_ADAPTER_DESC1 d;
        adapter->GetDesc1(&d);
        if ((d.Flags & DXGI_ADAPTER_FLAG_SOFTWARE) == 0 &&
            SUCCEEDED(D3D12CreateDevice(adapter.Get(), D3D_FEATURE_LEVEL_12_1, IID_PPV_ARGS(&g_dev))))
        {
            D3D12_FEATURE_DATA_D3D12_OPTIONS5 o5 = {};
            if (SUCCEEDED(g_dev->CheckFeatureSupport(D3D12_FEATURE_D3D12_OPTIONS5, &o5, sizeof o5)) &&
                o5.RaytracingTier >= D3D12_RAYTRACING_TIER_1_1)
                break;
            g_dev.Reset();
        }
    }
    if (!g_dev)
    {
        fprintf(stderr, "no GPU with inline ray tracing (DXR 1.1)\n");
        return 3;
    }
    D3D12_COMMAND_QUEUE_DESC qd = {};
    qd.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
    CHECK(g_dev->CreateCommandQueue(&qd, IID_PPV_ARGS(&g_queue)));
    CHECK(g_dev->CreateCommandAllocator(D3D12_COMMAND_LIST_TYPE_DIRECT, IID_PPV_ARGS(&g_alloc)));
    CHECK(g_dev->CreateCommandList(0, D3D12_COMMAND_LIST_TYPE_DIRECT, g_alloc.Get(), nullptr, IID_PPV_ARGS(&g_list)));
    CHECK(g_dev->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&g_fence)));
    g_event = CreateEventW(nullptr, FALSE, FALSE, nullptr);

    // the root signature: ModParams (b0 space50, 16 dwords), the debug buffer (u0 space50), the TLAS (t0 space50),
    // Global (b0 space0)
    D3D12_ROOT_PARAMETER rp[4] = {};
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
    rp[2].ParameterType = D3D12_ROOT_PARAMETER_TYPE_SRV;
    rp[2].Descriptor.ShaderRegister = 0;
    rp[2].Descriptor.RegisterSpace = 50;
    rp[3].ParameterType = D3D12_ROOT_PARAMETER_TYPE_CBV;
    rp[3].Descriptor.ShaderRegister = 0;
    rp[3].Descriptor.RegisterSpace = 0;
    D3D12_ROOT_SIGNATURE_DESC rsd = {};
    rsd.NumParameters = 4;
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
    CHECK(g_dev->CreateComputePipelineState(&pd, IID_PPV_ARGS(&pipeline)));

    // the scene: a BLAS per part; the TLAS is built before each step, from the step's matrices
    ComPtr<ID3D12Resource> vertices, tlas, scratch, instances;
    std::vector<ComPtr<ID3D12Resource>> blas(parts.size());
    D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS top = {};
    {
        const uint64_t vb_bytes = h.ntri ? uint64_t(h.ntri) * 36 : 36;
        vertices = make_buffer(D3D12_HEAP_TYPE_UPLOAD, vb_bytes, D3D12_RESOURCE_FLAG_NONE, D3D12_RESOURCE_STATE_GENERIC_READ);
        void *p = nullptr;
        CHECK(vertices->Map(0, nullptr, &p));
        memset(p, 0, vb_bytes);
        if (h.ntri)
            memcpy(p, triangles, size_t(h.ntri) * 36);
        vertices->Unmap(0, nullptr);
        std::vector<D3D12_RAYTRACING_GEOMETRY_DESC> geometry(parts.size());
        std::vector<D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_INPUTS> bottom(parts.size());
        std::vector<uint64_t> result(parts.size());
        uint64_t scratch_bytes = 0;
        for (size_t i = 0; i < parts.size(); ++i)
        {
            geometry[i].Type = D3D12_RAYTRACING_GEOMETRY_TYPE_TRIANGLES;
            geometry[i].Flags = D3D12_RAYTRACING_GEOMETRY_FLAG_OPAQUE;
            geometry[i].Triangles.VertexFormat = DXGI_FORMAT_R32G32B32_FLOAT;
            geometry[i].Triangles.VertexCount = parts[i].count * 3;
            geometry[i].Triangles.VertexBuffer.StartAddress = vertices->GetGPUVirtualAddress() + uint64_t(parts[i].first) * 36;
            geometry[i].Triangles.VertexBuffer.StrideInBytes = 12;
            bottom[i].Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_BOTTOM_LEVEL;
            bottom[i].DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
            bottom[i].NumDescs = 1;
            bottom[i].pGeometryDescs = &geometry[i];
            D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO info = {};
            g_dev->GetRaytracingAccelerationStructurePrebuildInfo(&bottom[i], &info);
            result[i] = info.ResultDataMaxSizeInBytes;
            if (info.ScratchDataSizeInBytes > scratch_bytes)
                scratch_bytes = info.ScratchDataSizeInBytes;
        }
        top.Type = D3D12_RAYTRACING_ACCELERATION_STRUCTURE_TYPE_TOP_LEVEL;
        top.DescsLayout = D3D12_ELEMENTS_LAYOUT_ARRAY;
        top.NumDescs = UINT(parts.size());
        D3D12_RAYTRACING_ACCELERATION_STRUCTURE_PREBUILD_INFO top_info = {};
        g_dev->GetRaytracingAccelerationStructurePrebuildInfo(&top, &top_info);
        if (top_info.ScratchDataSizeInBytes > scratch_bytes)
            scratch_bytes = top_info.ScratchDataSizeInBytes;
        tlas = make_buffer(D3D12_HEAP_TYPE_DEFAULT, top_info.ResultDataMaxSizeInBytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS,
                           D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE);
        scratch = make_buffer(D3D12_HEAP_TYPE_DEFAULT, scratch_bytes, D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS,
                              D3D12_RESOURCE_STATE_UNORDERED_ACCESS);
        instances = make_buffer(D3D12_HEAP_TYPE_UPLOAD, (parts.size() + 1) * sizeof(D3D12_RAYTRACING_INSTANCE_DESC),
                                D3D12_RESOURCE_FLAG_NONE, D3D12_RESOURCE_STATE_GENERIC_READ);
        top.InstanceDescs = instances->GetGPUVirtualAddress();
        // (one build a submission: they share the scratch buffer)
        for (size_t i = 0; i < parts.size(); ++i)
        {
            blas[i] = make_buffer(D3D12_HEAP_TYPE_DEFAULT, result[i], D3D12_RESOURCE_FLAG_ALLOW_UNORDERED_ACCESS,
                                  D3D12_RESOURCE_STATE_RAYTRACING_ACCELERATION_STRUCTURE);
            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC build = {};
            build.Inputs = bottom[i];
            build.DestAccelerationStructureData = blas[i]->GetGPUVirtualAddress();
            build.ScratchAccelerationStructureData = scratch->GetGPUVirtualAddress();
            g_list->BuildRaytracingAccelerationStructure(&build, 0, nullptr);
            uav_barrier(blas[i].Get());
            submit_and_wait();
        }
    }

    // the debug buffer (zeros), an upload buffer for the patches and Global, a readback buffer for the ranges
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
    // (its bounds-checked view: raw, the whole buffer)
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
    uint64_t out_bytes = 0;
    for (const auto &o : outs)
        out_bytes += o.second;
    ComPtr<ID3D12Resource> readback = make_buffer(D3D12_HEAP_TYPE_READBACK, out_bytes, D3D12_RESOURCE_FLAG_NONE,
                                                  D3D12_RESOURCE_STATE_COPY_DEST);
    ComPtr<ID3D12Resource> global = make_buffer(D3D12_HEAP_TYPE_UPLOAD, 4864, D3D12_RESOURCE_FLAG_NONE,
                                                D3D12_RESOURCE_STATE_GENERIC_READ);
    std::ofstream out(argv[3], std::ios::binary);
    for (uint32_t step = 0; step < h.nstep; ++step)
    {
        // the step's matrices: the TLAS anew
        void *p = nullptr;
        CHECK(instances->Map(0, nullptr, &p));
        for (size_t i = 0; i < parts.size(); ++i)
        {
            D3D12_RAYTRACING_INSTANCE_DESC instance = {};
            memcpy(instance.Transform, take(48), 48);
            instance.InstanceID = parts[i].id & 0xFFFFFF;
            instance.InstanceMask = parts[i].mask & 0xFF;
            instance.AccelerationStructure = blas[i]->GetGPUVirtualAddress();
            memcpy(static_cast<uint8_t *>(p) + i * sizeof instance, &instance, sizeof instance);
        }
        instances->Unmap(0, nullptr);
        {
            D3D12_BUILD_RAYTRACING_ACCELERATION_STRUCTURE_DESC build = {};
            build.Inputs = top;
            build.DestAccelerationStructureData = tlas->GetGPUVirtualAddress();
            build.ScratchAccelerationStructureData = scratch->GetGPUVirtualAddress();
            g_list->BuildRaytracingAccelerationStructure(&build, 0, nullptr);
            uav_barrier(tlas.Get());
        }
        uint32_t params[16];
        memcpy(params, take(64), 64);
        CHECK(global->Map(0, nullptr, &p));
        memcpy(p, take(4800), 4800);
        global->Unmap(0, nullptr);
        uint32_t npatch;
        memcpy(&npatch, take(4), 4);
        std::vector<ComPtr<ID3D12Resource>> uploads;
        for (uint32_t i = 0; i < npatch; ++i)
        {
            uint32_t offset, bytes;
            memcpy(&offset, take(4), 4);
            memcpy(&bytes, take(4), 4);
            const uint8_t *data = take((bytes + 3) & ~3u);
            if (uint64_t(offset) + bytes > h.buffer_bytes)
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
        g_list->SetComputeRootShaderResourceView(2, tlas->GetGPUVirtualAddress());
        g_list->SetComputeRootConstantBufferView(3, global->GetGPUVirtualAddress());
        g_list->Dispatch(h.groups, 1, 1);
        barrier(buffer.Get(), D3D12_RESOURCE_STATE_UNORDERED_ACCESS, D3D12_RESOURCE_STATE_COPY_SOURCE);
        uint64_t o = 0;
        for (const auto &r : outs)
        {
            g_list->CopyBufferRegion(readback.Get(), o, buffer.Get(), r.first, r.second);
            o += r.second;
        }
        barrier(buffer.Get(), D3D12_RESOURCE_STATE_COPY_SOURCE, D3D12_RESOURCE_STATE_COPY_DEST);
        submit_and_wait();
        D3D12_RANGE range = { 0, size_t(out_bytes) };
        CHECK(readback->Map(0, &range, &p));
        out.write(static_cast<const char *>(p), std::streamsize(out_bytes));
        readback->Unmap(0, nullptr);
    }
    if (!out)
    {
        fprintf(stderr, "can't write %s\n", argv[3]);
        return 1;
    }
    return 0;
}
