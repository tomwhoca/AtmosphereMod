// Weather feed: haze tunables from the sim's own METARs.
//
// A background thread is an in-process SimConnect client. It receives the
// METARs the AtmosphereMod EFB app sends over CommBus, plus ground altitude
// and local time, and maps them to tunables with haze_mapping.h. The add-on
// blends the result into T1..T6, T9 and T10 by T13 (0 = tunables.ini only,
// 1 = weather-driven), smoothed over about 30 s so station changes don't jump.
// With T15 (the haze field, on by default) the values come from all the
// stations around, weighted by distance from the aircraft, and the stations'
// own haze goes to the shaders in the station table, so the haze in each part
// of the view is that of the stations near it (cloud_stations.h).

#pragma once

#include <array>
#include <cstdint>
#include <filesystem>
#include <string>

namespace weather
{
constexpr size_t kTunableCount = 14;  // T0..T13, as in the add-on

// Starts the SimConnect thread; it retries until the sim's SimConnect server
// is up. Log: <log_dir>/weather.log. developer: a developer's install, with
// the pause hotkey and the weather holding in a pause (sim_paused).
void start(const std::filesystem::path &log_dir, bool developer);

// Signals the thread and waits briefly; never blocks indefinitely (it may be
// called while the process is exiting).
void stop();

// The aircraft's own radar controls, for the radar model: the PMDG 737's
// captain-side tilt knob (L:switch_794_73X). valid only when a PMDG 737 is
// loaded and the knob has been read. Any thread.
struct AircraftRadar
{
    bool valid = false;
    double tilt_position = 0.0;  // knob animation position, 0..100
    float tilt_deg = 0.0f;       // antenna tilt, up positive (provisional mapping, weather_feed.cpp)
};
AircraftRadar aircraft_radar();

// The user aircraft for its shadow on clouds (cloud tunables C13-C15). The
// shader orients the aircraft by the sun: heading_from_sun is the true heading
// minus the sun's true azimuth (computed from the sim's UTC and position).
// valid only in the cockpit view, where the camera is the aircraft. Any thread.
struct AircraftShadow
{
    bool valid = false;    // the feed has the aircraft (span > 0)
    bool cockpit = false;  // in the cockpit view: the camera is the aircraft
    float heading_from_sun = 0.0f;  // rad, clockwise seen from above
    float bank = 0.0f;              // rad, right wing down positive
    float span_m = 0.0f;
};
AircraftShadow aircraft_shadow();

// Freezing level (m above sea level) for the radar model: the latest METAR's
// temperature lapsed at 6.5 C/km from the station's elevation. NAN until a
// METAR with a temperature arrives. Any thread.
float freezing_level_m();

// The clouds' density by the day's temperature (cloud tunables C33's slot, notes/cloud-density.md): a cloud's water
// grows with height at the moist-adiabatic rate, faster in warmer air, and its extinction goes as the water^(2/3).
// That rate for the latest METAR's temperature (lapsed at 6.5 C/km) over the standard atmosphere's, to the 2/3, at
// the report's lowest cloud base (else 1,500 m above the station): 1 on a standard day, about 0.7 15 C colder.
// NAN until a METAR with a temperature arrives. Any thread.
float cloud_water_factor();

// For the airport lights' steps (developers): the sun's height at the aircraft (degrees, from the sim's UTC and
// position; NAN until the feed has the aircraft) and the haze's visibility there as drawn (km, 3 / the surface
// extinction, the app's weather line's; NAN until a METAR counts). Any thread.
float sun_elevation_deg();
float haze_visibility_km();

// Total ozone (Dobson units) over the aircraft, from the climatology
// (ozone_climatology.h) at its latitude and the sim's date. NAN until the feed
// has the aircraft. Any thread.
float ozone_du();

// The latest METAR's haze in a line, for the EFB app's settings ("KIND:
// continental haze, visibility ~68 km, humidity 46%"; with the haze field
// "KIND (+3): ...", the visibility the stations' around the aircraft); empty
// until a METAR arrives. Any thread.
std::string summary();

// The weather engine whose depicted METARs the feed uses while it feeds the sim
// ("Active Sky", for the EFB app's METAR link); empty while it uses the sim's.
// Any thread.
std::string metar_source();

// METAR anchoring of the clouds (cloud_stations.h): the station table the
// patched ch_cloudDensity reads from the debug buffer (tools/patch_dxil.py
// ANCHOR_TABLE) as it is now: fades and crossfades advance with time. With the
// haze field on, the stations' haze rows follow (HAZE_ROWS, header word 3 'HAZE')
// for the patched atmosphere passes, then the in-cloud fog's floor at the
// aircraft (FOG_FLOOR: below the nearest station's reported cloud base the
// cloud renderer adds no in-cloud fog). Returns the stations in use. Any thread
// (the add-on: once per present, after apply).
constexpr size_t kAnchorTableBytes = 16 + 16 * 8 * 33 + 32 * 8 + 16;
size_t cloud_anchor_table(std::array<uint8_t, kAnchorTableBytes> &out);

// The haze field (tunables.ini T15, on unless 0): the haze from all the
// stations around instead of the nearest one's. Any thread.
void set_haze_field(bool on);
bool haze_field();

// On a developer's install (start), for measuring: the sim's pause (SimConnect's Pause_EX1: the full pause, the
// active pause, or the aircraft's simulation paused); false elsewhere. While it lasts, the METAR fades and crossfades (cloud_anchor_table) and the haze's smoothing (apply)
// hold. The sim says when each pause begins and ends (MSFS 2024, 16 Nov 2026: PAUSE_SET 1 gives flag 1, the Esc
// menu 8, the active pause 4). Should it not say that a full or Esc-menu pause is over, its simulation clock
// running again ends it (SIMULATION TIME stops in those, not in the active pause; the UTC runs on in all).
// Any thread.
bool sim_paused();

// The pause hotkey (a developer's install only): the sim's full pause on, or off while the sim is paused. The feed's thread sends PAUSE_SET
// within 50 ms (MSFS 2024's own Toggle Pause key, PAUSE_TOGGLE, no longer pauses). Any thread.
void toggle_pause();

// The cloud density's clearance above the ground under the aircraft (m; tunables.ini C48, developers;
// cloud_stations.h kGroundClearM): below it clouds stay as the sim draws them. Any thread.
void set_ground_clear(float metres);

// How strong the haze from METARs is (T16): 1 as they report, 0..2.
void set_haze_strength(float strength);
float haze_strength();

// Present thread: advances the smoothing by dt_seconds and returns `ini` with
// the weather-driven tunables blended in by ini[13]. Returns `ini` unchanged
// until the first METAR arrives.
std::array<float, kTunableCount> apply(const std::array<float, kTunableCount> &ini, float dt_seconds);
} // namespace weather
