#pragma once

#include <cstdint>
#include <functional>
#include <string>

namespace noaa_gfs
{
constexpr int kGridN = 21;
constexpr int kHalfGrid = kGridN / 2;
constexpr int kGridSlices = 31;
constexpr int kGridCellFloats = kGridSlices + 1;  // 31 cloud slices + 1 surface rain rate (mm/h)
constexpr uint32_t kGridMagic = 0x52474D4Fu;  // 'OMGR'
constexpr size_t kGridTableBytes = 64 + static_cast<size_t>(kGridN) * kGridN * kGridCellFloats * sizeof(float);

using LogFn = std::function<void(const std::string &)>;

void start(LogFn log_fn);
void stop();

// Activate/deactivate global NOAA GFS download.
void set_active(bool active);

// Update scatter (0..1) and cell_blend (0..1) passed to the shader header.
void set_params(float scatter, float cell_blend);

// Update sim UTC time (seconds since 1970) and whether 24h historical weather mode is active.
void set_time(int64_t sim_utc_s, bool historical);

// Fill the 21x21 0.25-deg bilinear grid table (noaa_gfs::kGridTableBytes) around (lat_deg, lon_deg),
// interpolating smoothly between the two bracketing hourly forecast snapshots.
bool fill_grid_table(double lat_deg, double lon_deg, uint8_t *out);
} // namespace noaa_gfs
