#include "recorder.h"

#include "screen_shot.h"

#include <windows.h>

#include <cstdio>
#include <fstream>

using namespace reshade::api;
namespace fs = std::filesystem;

namespace recorder
{
namespace
{
bool readable(format f)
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

std::string megabytes(uint64_t bytes)
{
    return std::to_string((bytes + (1ull << 19)) >> 20) + " MB";
}

std::string gigabytes(uint64_t bytes)
{
    char text[32];
    snprintf(text, sizeof(text), "%.1f GB", double(bytes) / double(1ull << 30));
    return text;
}

std::string fixed(double value, int decimals)
{
    char text[32];
    snprintf(text, sizeof(text), "%.*f", decimals, value);
    return text;
}

// The room left on dir's drive (all of it when it can't be told).
uint64_t free_bytes(const fs::path &dir)
{
    std::error_code ec;
    const fs::space_info space = fs::space(dir, ec);
    return ec ? UINT64_MAX : space.available;
}
} // namespace

Recorder::~Recorder()
{
    // (the process going away without the add-on's unload: its threads are gone, a joinable std::thread would
    // terminate it)
    for (std::thread &t : m_threads)
        if (t.joinable())
            t.detach();
}

bool Recorder::busy() const
{
    return m_recording || m_reading || m_writers_running.load() > 0;
}

bool Recorder::start(const fs::path &dir, uint32_t id, const std::string &context, Log log, std::string &why)
{
    if (busy())
    {
        why = "recording " + std::to_string(m_id) + " isn't written yet";
        return false;
    }
    for (std::thread &t : m_threads)  // (the last recording's writers, done)
        if (t.joinable())
            t.join();
    m_threads.clear();
    std::error_code ec;
    fs::create_directories(dir, ec);
    if (ec)
    {
        why = "no folder " + dir.string() + " (" + ec.message() + ")";
        return false;
    }
    const uint64_t need = kMinFreeBytes + kMaxFrames * kFrameBytesGuess;
    if (const uint64_t room = free_bytes(dir); room < need)
    {
        why = "only " + gigabytes(room) + " free on the drive (a recording needs " + gigabytes(need) + ")";
        return false;
    }
    m_dir = dir;
    m_id = id;
    m_context = context;
    m_log = std::move(log);
    m_ended.clear();
    m_stop.clear();
    m_entries.clear();
    m_entries.reserve(kMaxFrames);
    m_copied = m_next_read = m_dropped = 0;
    m_gave_up = false;
    m_width = m_height = m_row = 0;
    m_format = format::unknown;
    {
        const std::lock_guard lock(m_queue_mutex);
        m_queue.clear();
        m_closed = false;
        m_fail_what.clear();
    }
    m_queued_bytes = 0;
    m_written = 0;
    m_failed = 0;
    m_skipped = 0;
    m_bytes_written = 0;
    m_writers_running = kWriters;
    for (int w = 0; w < kWriters; ++w)
        m_threads.emplace_back([this] { writer(); });
    m_start = std::chrono::steady_clock::now();
    m_recording = true;
    return true;
}

void Recorder::stop(const std::string &why)
{
    if (m_recording && m_stop.empty())
        m_stop = why;
}

void Recorder::present(effect_runtime *runtime, uint64_t present, uint64_t rendered)
{
    if (!m_recording && !m_reading)
        return;
    device *dev = runtime->get_device();
    if (m_device != nullptr && m_device != dev)
    {
        // (the device the copies were made on is gone: nothing of it can be read or freed here)
        end("the device changed");
        m_gave_up = true;
        finish_reading();
        m_fence = {};
        m_device = nullptr;
        return;
    }
    m_device = dev;
    m_last_present = present;
    read_done(dev);
    if (m_recording)
    {
        const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - m_start).count();
        std::string why;
        if (!m_stop.empty())
            why = m_stop;
        else if (m_copied >= kMaxFrames)
            why = std::to_string(kMaxFrames) + " presents";
        else if (ms >= kSeconds * 1000.0)
            why = fixed(kSeconds, 0) + " s";
        else if (m_queued_bytes.load() > kMaxQueuedBytes)
            why = "the writers fell behind (" + megabytes(m_queued_bytes.load()) + " waiting)";
        if (why.empty())
            copy(runtime, present, rendered, ms);
        else
            end(why);
    }
    if (m_reading)
    {
        bool pending = false;
        for (const Slot &s : m_slots)
            pending |= s.pending;
        if (pending && present - m_stopped_at > kGiveUpPresents)
        {
            m_log(true, "recording " + std::to_string(m_id) + ": " + std::to_string(m_copied - m_next_read) +
                            " copies the GPU hasn't done after " + std::to_string(kGiveUpPresents) + " presents, given up");
            m_gave_up = true;  // (their buffers are left alone: the GPU may still write them)
            pending = false;
        }
        if (!pending)
            finish_reading();
    }
}

void Recorder::copy(effect_runtime *runtime, uint64_t present, uint64_t rendered, double ms)
{
    device *dev = runtime->get_device();
    const resource back = runtime->get_current_back_buffer();
    const resource_desc desc = dev->get_resource_desc(back);
    const format f = format_to_default_typed(desc.texture.format, 0);
    if (desc.type != resource_type::texture_2d || desc.texture.samples != 1 || !readable(f))
    {
        end("the back buffer's format " + std::to_string(static_cast<uint32_t>(desc.texture.format)) +
            " (only 8- and 10-bit RGBA, not multisampled)");
        return;
    }
    const uint32_t width = desc.texture.width, height = desc.texture.height;
    const uint32_t row = (width + 63) & ~63u;  // (4 bytes a pixel: rows of a multiple of 256 bytes, as D3D12 wants)
    const uint64_t size = uint64_t(row) * 4 * height;
    if (m_width == 0)
    {
        m_width = width;
        m_height = height;
        m_row = row;
        m_format = f;
    }
    else if (width != m_width || height != m_height || f != m_format)
    {
        end("the back buffer changed (" + std::to_string(width) + " x " + std::to_string(height) + ")");
        return;
    }
    if (m_slot_bytes != size && !make_slots(dev, size))
    {
        end("no readback buffers of " + megabytes(size));
        return;
    }
    if (m_fence.handle == 0 && !dev->create_fence(0, fence_flags::none, &m_fence))
    {
        m_fence = {};
        end("no fence");
        return;
    }
    Slot &slot = m_slots[m_copied % kSlots];
    if (slot.pending)
    {
        ++m_dropped;  // (the GPU or the reading behind: this present isn't recorded)
        return;
    }
    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(back, resource_usage::present, resource_usage::copy_source);
    cmd->copy_texture_to_buffer(back, 0, nullptr, slot.buffer, 0, row, height);
    cmd->barrier(back, resource_usage::copy_source, resource_usage::present);
    queue->flush_immediate_command_list();
    if (!queue->signal(m_fence, m_fence_value + 1))
    {
        // (the copy is in flight without a fence to tell when it's done: its buffer is left alone)
        m_gave_up = true;
        end("the fence couldn't be signalled");
        return;
    }
    slot.fence_value = ++m_fence_value;
    slot.pending = true;
    slot.index = m_copied++;
    m_entries.push_back({present, rendered, ms});
}

bool Recorder::make_slots(device *dev, uint64_t size)
{
    free_slots(dev);
    for (Slot &s : m_slots)
        if (!dev->create_resource(resource_desc(size, memory_heap::readback, resource_usage::copy_dest), nullptr,
                                  resource_usage::copy_dest, &s.buffer))
        {
            s.buffer = {};
            free_slots(dev);
            return false;
        }
    m_slot_bytes = size;
    return true;
}

void Recorder::free_slots(device *dev)
{
    for (Slot &s : m_slots)
    {
        if (s.buffer.handle != 0 && dev != nullptr && !m_gave_up)
            dev->destroy_resource(s.buffer);
        s = Slot();
    }
    m_slot_bytes = 0;
}

void Recorder::read_done(device *dev)
{
    if (m_fence.handle == 0)
        return;
    const uint64_t done = dev->get_completed_fence_value(m_fence);
    for (;;)
    {
        Slot &s = m_slots[m_next_read % kSlots];
        if (!s.pending || s.fence_value > done)
            break;
        Frame frame;
        frame.index = s.index;
        void *mapped = nullptr;
        if (dev->map_buffer_region(s.buffer, 0, m_slot_bytes, map_access::read_only, &mapped) && mapped != nullptr)
        {
            const auto *bytes = static_cast<const uint8_t *>(mapped);
            frame.pixels.assign(bytes, bytes + m_slot_bytes);
            dev->unmap_buffer_region(s.buffer);
        }
        s.pending = false;
        ++m_next_read;
        if (frame.pixels.empty())
        {
            ++m_failed;
            continue;
        }
        m_queued_bytes += frame.pixels.size();
        {
            const std::lock_guard lock(m_queue_mutex);
            m_queue.push_back(std::move(frame));
        }
        m_queue_cv.notify_one();
    }
}

void Recorder::end(const std::string &why)
{
    if (!m_recording)
        return;
    m_recording = false;
    m_reading = true;
    m_ended = why;
    m_stopped_at = m_last_present;
}

void Recorder::finish_reading()
{
    m_reading = false;
    free_slots(m_device);
    write_index();
    {
        const std::lock_guard lock(m_queue_mutex);
        m_closed = true;
    }
    m_queue_cv.notify_all();
    const double seconds = m_entries.empty() ? 0.0 : m_entries.back().ms / 1000.0;
    const uint64_t rendered = m_entries.empty() ? 0 : m_entries.back().rendered - m_entries.front().rendered;
    m_log(false, "recording " + std::to_string(m_id) + ": " + std::to_string(m_entries.size()) + " presents in " +
                     fixed(seconds, 2) + " s, " + std::to_string(rendered) + " rendered frames (ended: " + m_ended +
                     (m_dropped ? "; " + std::to_string(m_dropped) + " presents skipped, the GPU behind" : "") +
                     "); writing them to " + m_dir.string());
}

void Recorder::write_index() const
{
    std::ofstream tsv(m_dir / "frames.tsv", std::ios::trunc);
    tsv << "index\tpresent\trendered\tms\n";
    for (size_t i = 0; i < m_entries.size(); ++i)
        tsv << i << '\t' << m_entries[i].present << '\t' << m_entries[i].rendered << '\t' << fixed(m_entries[i].ms, 3)
            << '\n';
    std::ofstream info(m_dir / "info.txt", std::ios::trunc);
    info << "recording = " << m_id << "\nwidth = " << m_width << "\nheight = " << m_height
         << "\nformat = " << static_cast<uint32_t>(m_format) << "\npresents = " << m_entries.size()
         << "\nskipped = " << m_dropped << "\nended = " << m_ended << '\n'
         << m_context;
}

void Recorder::writer()
{
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL);
    for (;;)
    {
        Frame frame;
        {
            std::unique_lock lock(m_queue_mutex);
            m_queue_cv.wait(lock, [this] { return !m_queue.empty() || m_closed; });
            if (m_queue.empty())
                break;
            frame = std::move(m_queue.front());
            m_queue.pop_front();
        }
        const uint64_t bytes = frame.pixels.size();
        if (free_bytes(m_dir) < kMinFreeBytes)
            ++m_skipped;
        else
        {
            screen_shot::Image image;
            image.width = m_width;
            image.height = m_height;
            image.bgr = screen_shot::to_bgr(frame.pixels.data(), m_row, m_width, m_height, m_format);
            frame.pixels = {};
            char name[32];
            snprintf(name, sizeof(name), "frame_%04u.png", frame.index);
            const fs::path path = m_dir / name;
            std::string what;
            if (screen_shot::write_png(image, path, what))
            {
                ++m_written;
                std::error_code ec;
                const uintmax_t written = fs::file_size(path, ec);
                if (!ec)
                    m_bytes_written += written;
            }
            else
            {
                ++m_failed;
                const std::lock_guard lock(m_queue_mutex);
                if (m_fail_what.empty())
                    m_fail_what = what;
            }
        }
        frame.pixels = {};
        m_queued_bytes -= bytes;
    }
    if (m_writers_running.fetch_sub(1) == 1)
    {
        std::string fail;
        {
            const std::lock_guard lock(m_queue_mutex);
            fail = m_fail_what;
        }
        const uint32_t failed = m_failed.load(), skipped = m_skipped.load();
        std::string message = "recording " + std::to_string(m_id) + " written: " + std::to_string(m_written.load()) +
                              " frames, " + megabytes(m_bytes_written.load());
        if (skipped != 0)
            message += "; " + std::to_string(skipped) + " not written, the drive under " + gigabytes(kMinFreeBytes) +
                       " free";
        if (failed != 0)
            message += "; " + std::to_string(failed) + " failed" + (fail.empty() ? "" : " (" + fail + ")");
        m_log(failed != 0 || skipped != 0, message);
    }
}

void Recorder::release(device *dev)
{
    if (m_device != nullptr && m_device != dev)
        return;  // (another device's: the slots and the fence belong to m_device)
    if (m_recording)
        end("the device went away");
    if (m_reading)
    {
        // (the copies in flight aren't read: the device is going, its GPU work done)
        for (Slot &s : m_slots)
            s.pending = false;
        finish_reading();
    }
    free_slots(dev);
    if (m_fence.handle != 0 && dev != nullptr)
        dev->destroy_fence(m_fence);
    m_fence = {};
    m_device = nullptr;
}

void Recorder::join()
{
    {
        const std::lock_guard lock(m_queue_mutex);
        m_closed = true;
    }
    m_queue_cv.notify_all();
    for (std::thread &t : m_threads)
        if (t.joinable())
            t.join();
    m_threads.clear();
}
} // namespace recorder
