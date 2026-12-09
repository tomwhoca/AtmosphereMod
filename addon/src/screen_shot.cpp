#include "screen_shot.h"

#include <windows.h>
#include <objbase.h>
#include <oleauto.h>
#include <wincodec.h>

#include <cstdio>
#include <cstring>
#include <mutex>
#include <thread>
#include <utility>

using namespace reshade::api;

namespace screen_shot
{
namespace
{
std::mutex g_thread_mutex;
std::thread g_thread;

bool supported(format f)
{
    switch (f)
    {
    case format::r8g8b8a8_unorm:
    case format::r8g8b8x8_unorm:
    case format::b8g8r8a8_unorm:
    case format::b8g8r8x8_unorm:
    case format::r10g10b10a2_unorm:
    case format::b10g10r10a2_unorm:
        return true;
    default:
        return false;
    }
}

uint8_t ten_to_eight(uint32_t v)
{
    return static_cast<uint8_t>((v * 255 + 511) / 1023);
}

// The image through WIC as a JPEG or a PNG: true, or false and what failed.
bool write_image(const Image &image, const std::filesystem::path &path, bool png, std::string &what)
{
    const HRESULT co = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    IWICImagingFactory *factory = nullptr;
    IWICStream *stream = nullptr;
    IWICBitmapEncoder *encoder = nullptr;
    IWICBitmapFrameEncode *frame = nullptr;
    IPropertyBag2 *props = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&factory));
    what = "the imaging factory";
    if (SUCCEEDED(hr))
    {
        what = "the file";
        hr = factory->CreateStream(&stream);
        if (SUCCEEDED(hr))
            hr = stream->InitializeFromFilename(path.c_str(), GENERIC_WRITE);
    }
    if (SUCCEEDED(hr))
    {
        what = "the encoder";
        hr = factory->CreateEncoder(png ? GUID_ContainerFormatPng : GUID_ContainerFormatJpeg, nullptr, &encoder);
        if (SUCCEEDED(hr))
            hr = encoder->Initialize(stream, WICBitmapEncoderNoCache);
        if (SUCCEEDED(hr))
            hr = encoder->CreateNewFrame(&frame, &props);
    }
    if (SUCCEEDED(hr) && !png)
    {
        PROPBAG2 option = {};
        option.pstrName = const_cast<LPOLESTR>(L"ImageQuality");
        VARIANT quality;
        VariantInit(&quality);
        quality.vt = VT_R4;
        quality.fltVal = 0.92f;
        props->Write(1, &option, &quality);  // (the default quality if it isn't taken)
    }
    if (SUCCEEDED(hr))
        hr = frame->Initialize(props);
    if (SUCCEEDED(hr))
    {
        what = "the image";
        hr = frame->SetSize(image.width, image.height);
        WICPixelFormatGUID pixel_format = GUID_WICPixelFormat24bppBGR;
        if (SUCCEEDED(hr))
            hr = frame->SetPixelFormat(&pixel_format);
        if (SUCCEEDED(hr) && pixel_format != GUID_WICPixelFormat24bppBGR)
            hr = E_FAIL;
        if (SUCCEEDED(hr))
            hr = frame->WritePixels(image.height, image.width * 3, static_cast<UINT>(image.bgr.size()),
                                    const_cast<BYTE *>(image.bgr.data()));
        if (SUCCEEDED(hr))
            hr = frame->Commit();
        if (SUCCEEDED(hr))
            hr = encoder->Commit();
    }
    for (IUnknown *p : {static_cast<IUnknown *>(props), static_cast<IUnknown *>(frame), static_cast<IUnknown *>(encoder),
                        static_cast<IUnknown *>(stream), static_cast<IUnknown *>(factory)})
        if (p != nullptr)
            p->Release();
    if (SUCCEEDED(co))
        CoUninitialize();
    if (FAILED(hr))
    {
        char code[16];
        snprintf(code, sizeof(code), "0x%08lX", static_cast<unsigned long>(hr));
        what += std::string(" failed (") + code + ")";
        return false;
    }
    what.clear();
    return true;
}
}

bool Grabber::copy(effect_runtime *runtime, command_list *cmd)
{
    m_copied = false;
    device *dev = runtime->get_device();
    const resource back = runtime->get_current_back_buffer();
    const resource_desc desc = dev->get_resource_desc(back);
    const format f = format_to_default_typed(desc.texture.format, 0);
    if (desc.type != resource_type::texture_2d || desc.texture.samples != 1 || !supported(f))
    {
        m_why = "the back buffer's format " + std::to_string(static_cast<uint32_t>(desc.texture.format)) +
                " (only 8- and 10-bit RGBA, not multisampled)";
        return false;
    }
    const uint32_t width = desc.texture.width, height = desc.texture.height;
    const uint32_t row = (width + 63) & ~63u;  // (4 bytes a pixel: rows of a multiple of 256 bytes, as D3D12 wants)
    const uint64_t size = uint64_t(row) * 4 * height;
    if (m_buffer.handle == 0 || m_size != size)
    {
        release(dev);
        if (!dev->create_resource(resource_desc(size, memory_heap::readback, resource_usage::copy_dest), nullptr,
                                  resource_usage::copy_dest, &m_buffer))
        {
            m_buffer = {};
            m_why = "no readback buffer of " + std::to_string(size) + " bytes";
            return false;
        }
        m_size = size;
    }
    cmd->barrier(back, resource_usage::present, resource_usage::copy_source);
    cmd->copy_texture_to_buffer(back, 0, nullptr, m_buffer, 0, row, height);
    cmd->barrier(back, resource_usage::copy_source, resource_usage::present);
    m_width = width;
    m_height = height;
    m_row = row;
    m_format = f;
    m_copied = true;
    m_why.clear();
    return true;
}

Image Grabber::read(device *dev) const
{
    Image image;
    if (!m_copied || m_buffer.handle == 0)
    {
        image.why = m_why.empty() ? "no copy of the back buffer" : m_why;
        return image;
    }
    void *mapped = nullptr;
    if (!dev->map_buffer_region(m_buffer, 0, m_size, map_access::read_only, &mapped) || mapped == nullptr)
    {
        image.why = "the back buffer's copy couldn't be read";
        return image;
    }
    image.width = m_width;
    image.height = m_height;
    image.bgr = to_bgr(static_cast<const uint8_t *>(mapped), m_row, m_width, m_height, m_format);
    dev->unmap_buffer_region(m_buffer);
    return image;
}

std::vector<uint8_t> to_bgr(const uint8_t *src_rows, uint32_t row, uint32_t width, uint32_t height, format f)
{
    std::vector<uint8_t> bgr(size_t(width) * height * 3);
    const bool bgra = f == format::b8g8r8a8_unorm || f == format::b8g8r8x8_unorm;
    const bool ten = f == format::r10g10b10a2_unorm || f == format::b10g10r10a2_unorm;
    const bool ten_bgr = f == format::b10g10r10a2_unorm;
    for (uint32_t y = 0; y < height; ++y)
    {
        const uint8_t *src = src_rows + size_t(y) * row * 4;
        uint8_t *dst = bgr.data() + size_t(y) * width * 3;
        for (uint32_t x = 0; x < width; ++x, src += 4, dst += 3)
        {
            if (ten)
            {
                // (R10G10B10A2: red in the low 10 bits; B10G10R10A2: blue)
                uint32_t v;
                memcpy(&v, src, 4);
                const uint8_t lo = ten_to_eight(v & 1023), mid = ten_to_eight((v >> 10) & 1023),
                              hi = ten_to_eight((v >> 20) & 1023);
                dst[0] = ten_bgr ? lo : hi;
                dst[1] = mid;
                dst[2] = ten_bgr ? hi : lo;
            }
            else
            {
                dst[0] = bgra ? src[0] : src[2];
                dst[1] = src[1];
                dst[2] = bgra ? src[2] : src[0];
            }
        }
    }
    return bgr;
}

void Grabber::release(device *dev)
{
    if (m_buffer.handle != 0 && dev != nullptr)
        dev->destroy_resource(m_buffer);
    m_buffer = {};
    m_size = 0;
    m_copied = false;
}

void save_jpeg_async(Image image, std::filesystem::path path, std::function<void(bool, const std::string &)> done)
{
    const std::lock_guard lock(g_thread_mutex);
    if (g_thread.joinable())
        g_thread.join();
    g_thread = std::thread([image = std::move(image), path = std::move(path), done = std::move(done)]() {
        std::string what;
        const bool ok = write_image(image, path, false, what);
        done(ok, ok ? path.string() : what);
    });
}

bool write_png(const Image &image, const std::filesystem::path &path, std::string &what)
{
    return write_image(image, path, true, what);
}

void join()
{
    const std::lock_guard lock(g_thread_mutex);
    if (g_thread.joinable())
        g_thread.join();
}
}
