// A capture's screenshot (<id>_screen.jpg): the frame the capture's data comes from. Each time the capture copies the
// debug buffer (advance_capture, in the present), the back buffer is copied on the GPU too, into a readback buffer of
// its own (no stall); the copy whose data the capture writes is read then, and written as a JPEG on a thread of its
// own. (2 Dec 2026, the user: a screenshot with each capture, at the same moment; ShareX on the capture's key had
// taken the key from the sim, so no capture armed.)
#pragma once

#include <reshade.hpp>

#include <cstdint>
#include <filesystem>
#include <functional>
#include <string>
#include <vector>

namespace screen_shot
{
struct Image
{
    uint32_t width = 0, height = 0;
    std::vector<uint8_t> bgr;  // rows of 8-bit blue, green, red, top first
    std::string why;           // why there is none (empty when there is one)

    bool empty() const { return bgr.empty(); }
};

// The back buffer's copies (one readback buffer, made again when the back buffer's size changes). Present thread only.
class Grabber
{
public:
    // Records a copy of the back buffer (reshade_present: the frame about to be shown, in the present state) into the
    // readback buffer, on cmd (the queue's immediate list, flushed by the caller). False (and why()) for a format
    // other than the 8-bit and 10-bit RGBA ones, or a multisampled back buffer.
    bool copy(reshade::api::effect_runtime *runtime, reshade::api::command_list *cmd);
    // The last copy's image, once the GPU has done it (the caller waits as for the debug buffer's copy).
    Image read(reshade::api::device *dev) const;
    void release(reshade::api::device *dev);
    const std::string &why() const { return m_why; }

private:
    reshade::api::resource m_buffer = {};
    uint64_t m_size = 0;
    uint32_t m_width = 0, m_height = 0, m_row = 0;  // m_row: pixels a row in the buffer (256-byte rows)
    reshade::api::format m_format = reshade::api::format::unknown;
    bool m_copied = false;
    std::string m_why;
};

// Rows of 4-byte pixels in format f (row: pixels a row in src) as 8-bit blue, green, red rows.
std::vector<uint8_t> to_bgr(const uint8_t *src, uint32_t row, uint32_t width, uint32_t height, reshade::api::format f);

// Writes image to path as a JPEG (Windows Imaging Component) on a thread of its own (one at a time: a second waits for
// the first), then done(ok, what happened). join() waits for it (the add-on's unload).
void save_jpeg_async(Image image, std::filesystem::path path, std::function<void(bool, const std::string &)> done);
void join();

// Writes image to path as a PNG (Windows Imaging Component) on the caller's thread: true, or false and what failed
// (recorder.h's frames: lossless, so the analysis sees the sim's pixels, not JPEG blocks).
bool write_png(const Image &image, const std::filesystem::path &path, std::string &what);
}
