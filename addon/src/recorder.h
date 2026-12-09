// The frame recorder (developers only: the hotkey "record", hotkeys.h kRecord). The back buffer at every present
// for a few seconds, saved as PNGs (lossless: the analysis sees the sim's pixels, not JPEG blocks) with each
// present's number, its time and the sim's rendered frames so far. Issues seen only in motion (flicker, the ground's
// lights changing a second after the camera moves) can then be studied frame by frame (tools/recording.py).
// (8 Dec 2026, the user: "a live analyzing tool ... for issues that are visible in motion".)
//
// The copies: as the capture's screenshot (screen_shot.h), the back buffer in the present state copied on the
// queue's immediate list into a readback buffer; here a ring of them, each read once a fence says the GPU has done
// its copy, then converted and written by writer threads below normal priority. A recording ends after kMaxFrames
// presents or kSeconds, at the key again, or early when the writers fall behind (kMaxQueuedBytes waiting in memory);
// it doesn't start, and stops writing, when its drive would have less than kMinFreeBytes left.
//
// With frame generation the sim presents ~3 times a rendered frame (generated frames between): the rendered frames
// counted at each present (ch_volumetric_clouds_render's dispatches) tell them apart in the analysis.

#pragma once

#include <reshade.hpp>

#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <filesystem>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace recorder
{
constexpr uint32_t kMaxFrames = 150;               // presents a recording copies at most
constexpr double kSeconds = 3.0;                   // ... and its length
constexpr uint32_t kSlots = 8;                     // readback buffers in flight
constexpr uint64_t kMaxQueuedBytes = 3ull << 30;  // frames read, not yet written (150 at 2560 x 1440: 2.2 GB)
constexpr uint64_t kMinFreeBytes = 2ull << 30;     // what a recording leaves free on its drive
constexpr uint64_t kFrameBytesGuess = 6ull << 20;  // a frame's PNG, for the room a recording needs
constexpr uint64_t kGiveUpPresents = 600;          // copies the GPU hasn't done by then are given up
constexpr int kWriters = 2;

// The add-on's events.log (from the present thread and the writers).
using Log = std::function<void(bool warning, const std::string &message)>;

class Recorder
{
public:
    ~Recorder();
    // Starts recording into dir (made), numbered id; context: lines for its info.txt (what the mod ran with).
    // False and why if one is still recording or being written, or the drive has too little room.
    bool start(const std::filesystem::path &dir, uint32_t id, const std::string &context, Log log, std::string &why);
    // Ends the recording at the next present (the presents copied so far are kept).
    void stop(const std::string &why);
    bool recording() const { return m_recording; }
    // Recording, or its frames still being read or written.
    bool busy() const;
    // Each present (the present thread): reads the copies the GPU has done; while recording, copies this one.
    void present(reshade::api::effect_runtime *runtime, uint64_t present, uint64_t rendered);
    // The GPU's resources (the device going away; a recording ends with what it has read).
    void release(reshade::api::device *dev);
    // Waits for the writers (the add-on's unload).
    void join();

private:
    struct Slot
    {
        reshade::api::resource buffer = {};
        uint64_t fence_value = 0;
        bool pending = false;
        uint32_t index = 0;
    };
    struct Entry
    {
        uint64_t present = 0, rendered = 0;
        double ms = 0.0;
    };
    struct Frame
    {
        uint32_t index = 0;
        std::vector<uint8_t> pixels;  // rows of m_row 4-byte pixels
    };

    void copy(reshade::api::effect_runtime *runtime, uint64_t present, uint64_t rendered, double ms);
    bool make_slots(reshade::api::device *dev, uint64_t size);
    void free_slots(reshade::api::device *dev);
    void read_done(reshade::api::device *dev);
    void finish_reading();
    void write_index() const;
    void writer();
    void end(const std::string &why);

    // the present thread's
    bool m_recording = false;
    bool m_reading = false;  // stopped, its copies still to be read
    std::string m_stop;      // stop()'s why, for the next present
    std::filesystem::path m_dir;
    uint32_t m_id = 0;
    std::string m_context, m_ended;
    Log m_log;
    std::chrono::steady_clock::time_point m_start;
    std::vector<Entry> m_entries;  // by copy
    uint32_t m_copied = 0, m_next_read = 0, m_dropped = 0;
    uint64_t m_stopped_at = 0, m_last_present = 0;
    bool m_gave_up = false;  // copies the GPU may still write: their buffers are left alone, not freed
    std::array<Slot, kSlots> m_slots = {};
    uint64_t m_slot_bytes = 0;
    reshade::api::fence m_fence = {};
    uint64_t m_fence_value = 0;
    reshade::api::device *m_device = nullptr;

    // the frame's layout, set before the first frame is queued (the writers read it after)
    uint32_t m_width = 0, m_height = 0, m_row = 0;
    reshade::api::format m_format = reshade::api::format::unknown;

    // the writers'
    std::mutex m_queue_mutex;
    std::condition_variable m_queue_cv;
    std::deque<Frame> m_queue;
    bool m_closed = false;  // no more frames come (m_queue_mutex)
    std::atomic<uint64_t> m_queued_bytes{0};
    std::atomic<int> m_writers_running{0};
    std::atomic<uint32_t> m_written{0}, m_failed{0}, m_skipped{0};
    std::atomic<uint64_t> m_bytes_written{0};
    std::string m_fail_what;  // the first failure's (m_queue_mutex)
    std::vector<std::thread> m_threads;
};
} // namespace recorder
