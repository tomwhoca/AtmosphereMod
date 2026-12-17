#include "weather_feed.h"

#include "activesky.h"
#include "cloud_stations.h"
#include "haze_mapping.h"
#include "ozone_climatology.h"
#include "settings_bridge.h"

#include <windows.h>
#pragma warning(push, 0)  // the SDK header trips /W4
#include <SimConnect.h>
#pragma warning(pop)

#include <share.h>

#include <algorithm>
#include <atomic>
#include <cstddef>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <utility>

namespace weather
{
namespace
{
enum : DWORD
{
    kDefAircraft = 1, kReqAircraft = 1, kDefAirport = 2, kReqAirport = 2, kDefRadar = 3, kReqRadar = 3,
    kReqAircraftPath = 4, kDefShadow = 5, kReqShadow = 5, kEvtMetar = 10, kEvtAircraftLoaded = 11,
    kEvtSettings = 12,   // the EFB app's settings (settings_bridge.h)
    kEvtPause = 13,      // the sim's pause state (Pause_EX1)
    kEvtPauseSet = 14,   // PAUSE_SET, for the pause hotkey
    kReqStation0 = 100,  // ... + kStationRequests: the anchoring stations' facility data
};
constexpr DWORD kStationRequests = 16;

// The user aircraft for its shadow on clouds (C13-C15), every visual frame.
// Order of kShadowVars.
struct ShadowVars
{
    double heading_rad, bank_rad, span_ft, zulu_s, day_of_year, year, lat, lon, camera_state, view_type;
};
const struct { const char *name, *units; } kShadowVars[] = {
    { "PLANE HEADING DEGREES TRUE", "radians" },
    { "PLANE BANK DEGREES", "radians" },  // positive = left wing down (FSUIPC/SimConnect convention)
    { "WING SPAN", "feet" },
    { "ZULU TIME", "seconds" },
    { "ZULU DAY OF YEAR", "number" },
    { "ZULU YEAR", "number" },
    { "PLANE LATITUDE", "degrees" },
    { "PLANE LONGITUDE", "degrees" },
    { "CAMERA STATE", "number" },          // logged only: MSFS 2024 reported 32/35 in flight, not the SDK's 2
    { "CAMERA VIEW TYPE AND INDEX:0", "number" },  // 1 pilot, 2 instruments, 3 quickview: all in the cockpit
};
static_assert(sizeof(ShadowVars) == std::size(kShadowVars) * sizeof(double));
constexpr double kPi = 3.14159265358979323846;

// The PMDG 737's weather-radar panel knobs (tilt and gain, left and right),
// animation positions 0..100. The PMDG doesn't pass its tilt to the sim's
// radar, so the radar model reads its knob L:vars.
struct RadarKnobs
{
    double tilt_l, tilt_r, gain_l, gain_r;
};
const char *const kRadarKnobVars[] = { "L:switch_794_73X", "L:switch_795_73X", "L:switch_923_73X", "L:switch_922_73X" };
static_assert(sizeof(RadarKnobs) == std::size(kRadarKnobVars) * sizeof(double));

// Tilt knob position -> antenna tilt (deg, up positive). Provisional: linear,
// 50 = 0, the ends +-15 deg (the WXR-2100's range); calibrate against the ND's
// tilt readout (weather.log logs every knob change).
constexpr double kTiltCentre = 50.0, kTiltDegPerUnit = 15.0 / 50.0;

// CommBus events, shared with efb/PackageSources/AtmoWeather/src/AtmoWeather.tsx.
const char *const kMetarEvent = "AtmosphereMod.Metar";
const char *const kRequestEvent = "AtmosphereMod.Request";

// The METAR anchoring's survey (cloud_stations.h): besides the aircraft's
// nearest station (every minute), the stations nearest points ahead, to the
// sides and behind it, one every 15 s in turn, so stations are blended in
// before the aircraft gets to them, and the haze has stations all around
// (behind, too, at the start of a flight). After a jump in place or time
// (a new flight, a teleport, live weather to historical and back) all of them
// 1 s apart, so they're all in while their METARs still apply at once
// (anchor::kInstantS). Bearings relative to the heading.
constexpr struct { double bearing_deg, km; } kSurveyPoints[] = { { 0.0, 50.0 },    { 0.0, 110.0 }, { -60.0, 60.0 },
                                                                  { 60.0, 60.0 },  { -125.0, 80.0 },
                                                                  { 125.0, 80.0 }, { 180.0, 70.0 } };
constexpr ULONGLONG kSurveyIntervalMs = 15000;
constexpr ULONGLONG kSurveyBurstMs = 1000;
// After a jump in place or time, the haze follows the METARs at once, not smoothed (kSmoothingSeconds), for this
// long: the other place's or time's weather comes at once, as the stations' does.
constexpr ULONGLONG kHazeInstantMs = 60000;

// Order of kAircraftVars.
struct AircraftVars
{
    double ground_m, local_time_s, agl_m, lat, lon, sim_time_s;
};
const struct { const char *name, *units; } kAircraftVars[] = {
    { "GROUND ALTITUDE", "meters" },
    { "LOCAL TIME", "seconds" },
    { "PLANE ALT ABOVE GROUND", "meters" },
    { "PLANE LATITUDE", "degrees" },
    { "PLANE LONGITUDE", "degrees" },
    { "SIMULATION TIME", "seconds" },  // stops in a pause (set_pause)
};
static_assert(sizeof(AircraftVars) == std::size(kAircraftVars) * sizeof(double));

// Tunables the weather drives, and their place in haze::Tunables order.
constexpr size_t kDriven[] = { 1, 2, 3, 4, 5, 6, 9, 10 };
constexpr float kSmoothingSeconds = 30.0f;
constexpr double kGroundSmoothingSeconds = 300.0;  // terrain under a cruising aircraft changes fast
// A position update farther than this from the last (they come every 10 s)
// is a jump: a new flight, slew or teleport.
constexpr double kJumpDeg = 0.3;
// How long a METAR asked for where the aircraft isn't yet waits for the
// position updates to get there (a jump they haven't shown yet).
constexpr ULONGLONG kHoldMetarMs = 30000;
// Freezing level for the radar model: the METAR temperature lapsed at the
// standard 6.5 C/km from the station's elevation (SimConnect facility data).
constexpr double kLapseRatePerKm = 6.5;
// The clouds' density by the day's temperature (cloud_water_factor): at the reported cloud base, else this far
// above the station
constexpr double kCloudWaterBaseM = 1500.0;

std::thread g_thread;
std::atomic<bool> g_stop{false};
std::atomic<bool> g_finished{true};
FILE *g_log = nullptr;

std::mutex g_mutex;  // guards the fields below
haze::Inputs g_inputs;
bool g_have_ground = false;
double g_ground_clear_m = anchor::kGroundClearM;  // (set_ground_clear)
double g_last_lat = 0.0, g_last_lon = 0.0;
bool g_loading = false;              // the sim reports a placeholder position (loading a flight)
haze::Metar g_held_metar;            // the aircraft's METAR, asked for where the aircraft isn't yet
ULONGLONG g_held_since = 0;
std::array<float, std::size(kDriven)> g_target = {};
bool g_have_target = false;
std::string g_summary;                   // the METAR's haze in a line, for the EFB app's settings
std::string g_station;                   // METAR station whose elevation was requested
double g_station_elevation_m = NAN;      // NAN until the facility data arrives
double g_station_lat = NAN, g_station_lon = NAN;  // ... its position (facility data)
double g_metar_lat = NAN, g_metar_lon = NAN;      // the aircraft's when the METAR was requested
double g_heading_rad = NAN;                       // the aircraft's true heading, for the survey
struct SurveyPoint
{
    double lat = NAN, lon = NAN;
    ULONGLONG sent = 0;
};
std::array<SurveyPoint, 8> g_survey_sent = {};  // recent survey requests: their METARs aren't the aircraft's
size_t g_survey_next = 0;
std::array<std::string, kStationRequests> g_station_requests;  // facility data request -> station
DWORD g_station_request_next = 0;
std::atomic<bool> g_jumped{false};  // ask for METARs now
double g_logged_freezing_m = NAN;
double g_logged_cloud_water = NAN;  // (cloud_water_factor, as last logged)
bool g_pmdg737 = false;                  // from the loaded aircraft's config path
RadarKnobs g_knobs = {};
bool g_have_knobs = false;
RadarKnobs g_logged_knobs = { -1.0, -1.0, -1.0, -1.0 };
AircraftShadow g_shadow;
float g_sun_elevation_deg = NAN, g_haze_visibility_km = NAN;  // (sun_elevation_deg, haze_visibility_km)
double g_logged_camera = -1.0;
ULONGLONG g_shadow_logged = 0;
double g_ozone_du = NAN;  // the climatology at the aircraft (ozone_climatology.h)
double g_logged_ozone_du = NAN;
anchor::HazeBlend g_haze_blend;  // tunables.ini's haze and T13 (apply), for the table's haze rows
bool g_have_blend = false;
size_t g_haze_stations = 0;      // stations the aircraft's haze came from (0: the nearest METAR's)
int64_t g_newest_report = -1;    // the newest METAR's report_time (haze_mapping.h), for stale reports
int64_t g_clock_min = -1;        // the sim's UTC, minutes since 1970 (haze::clock_minutes), each frame
ULONGLONG g_clock_moved = 0;     // when the sim's clock last moved at once (GetTickCount64)
std::atomic<ULONGLONG> g_haze_instant_until{0};  // (GetTickCount64) kHazeInstantMs after a jump in place or time
std::atomic<bool> g_clock_jumped{false};  // ask for METARs again, once the sim has the other time's weather
std::string g_stale_logged;      // the last stale report logged

// The sim's pause (Pause_EX1's flags), on a developer's install only (start): any pause holds the weather's
// clock (now_s), so the METAR fades and crossfades and the haze's smoothing hold too, and logs of the GPU times
// taken in one pause compare. Elsewhere the weather runs on in a pause, as before. The flags: 1 full pause (PAUSE_SET 1), 4 active pause, 8 the
// aircraft's simulation paused, traffic still running (the Esc menu); 2 isn't used any more.
constexpr DWORD kPauseFlags = 1 | 4 | 8;
std::atomic<DWORD> g_pause_flags{0};
ULONGLONG g_held_ms = 0;     // the weather's clock behind the PC's: time paused before this pause
ULONGLONG g_pause_from = 0;  // (GetTickCount64) when this pause began, 0 while the sim runs
double g_pause_sim_s = NAN;  // the sim's SIMULATION TIME in this pause (the first position update's)
std::atomic<bool> g_pause_toggle{false};  // the pause hotkey, for the feed's thread
std::atomic<bool> g_developer{false};

std::atomic<bool> g_haze_field{true};  // T15
std::atomic<float> g_haze_strength{1.0f};  // T16

// Present thread only.
std::array<float, std::size(kDriven)> g_smoothed = {};
bool g_smoothed_valid = false;

void log(const char *fmt, ...)
{
    if (g_log == nullptr)
        return;
    SYSTEMTIME t;
    GetLocalTime(&t);
    char line[1024];
    va_list args;
    va_start(args, fmt);
    vsnprintf(line, sizeof(line), fmt, args);
    va_end(args);
    fprintf(g_log, "%02u:%02u:%02u %s\n", t.wHour, t.wMinute, t.wSecond, line);
    fflush(g_log);
}

anchor::StationSet g_stations([](const std::string &line) { log("%s", line.c_str()); });
activesky::ActiveSky g_activesky([](const std::string &line) { log("%s", line.c_str()); });
engine::WeatherEngine &g_engine = g_activesky;  // weather thread only
std::atomic<const char *> g_feeding_engine{nullptr};  // g_engine's name while it feeds the sim (metar_source)

// Caller holds g_mutex. The weather's clock (s): the PC's, stopped while the sim is paused.
double now_s()
{
    const ULONGLONG tick = GetTickCount64();
    const ULONGLONG held = g_held_ms + (g_pause_from != 0 ? tick - g_pause_from : 0);
    return static_cast<double>(tick - held) * 0.001;
}

std::string pause_text(DWORD flags)
{
    std::string out;
    for (const auto &[bit, name] : { std::pair<DWORD, const char *>{ 1, "full pause" }, { 4, "active pause" },
                                     { 8, "the aircraft's simulation paused" }, { 2, "legacy pause" } })
        if (flags & bit)
            out += std::string(out.empty() ? "" : ", ") + name;
    return out.empty() ? "running" : out;
}

// Caller holds g_mutex. The sim's pause state (Pause_EX1's flags); `why` for the log.
void set_pause(DWORD flags, const char *why)
{
    const DWORD before = g_pause_flags.exchange(flags);
    if (flags == before)
        return;
    const ULONGLONG tick = GetTickCount64();
    const bool paused = (flags & kPauseFlags) != 0;
    if (paused && g_pause_from == 0)
    {
        g_pause_from = tick;
        g_pause_sim_s = NAN;
        log("the sim is paused (%s, %s): the METAR fades and the haze hold", pause_text(flags).c_str(), why);
    }
    else if (!paused && g_pause_from != 0)
    {
        const ULONGLONG held = tick - g_pause_from;
        g_held_ms += held;
        g_pause_from = 0;
        log("the sim runs again (%s): the METAR fades and the haze go on, held %.0f s", why, held * 0.001);
    }
    else
        log("the sim's pause: %s (%s)", pause_text(flags).c_str(), why);
}

// The sun's azimuth (clockwise from true north) and elevation, radians, from
// the low-precision formulas of the Astronomical Almanac (~0.01 deg, 1950-2050).
void sun_position(double year, double day_of_year, double utc_s, double lat_deg, double lon_deg, double &azimuth,
                  double &elevation)
{
    const double deg = kPi / 180.0;
    const double leap_days = year > 2000.0 ? std::floor((year - 2001.0) / 4.0) + 1.0 : 0.0;
    const double n = (year - 2000.0) * 365.0 + leap_days + (day_of_year - 1.0) + utc_s / 86400.0 - 0.5;
    const double mean_longitude = std::fmod(280.460 + 0.9856474 * n, 360.0);
    const double anomaly = (357.528 + 0.9856003 * n) * deg;
    const double longitude = (mean_longitude + 1.915 * std::sin(anomaly) + 0.020 * std::sin(2.0 * anomaly)) * deg;
    const double obliquity = (23.439 - 0.0000004 * n) * deg;
    const double ra = std::atan2(std::cos(obliquity) * std::sin(longitude), std::cos(longitude));
    const double dec = std::asin(std::sin(obliquity) * std::sin(longitude));
    const double gmst_deg = std::fmod(18.697374558 + 24.06570982441908 * n, 24.0) * 15.0;
    const double hour_angle = (gmst_deg + lon_deg) * deg - ra;
    const double lat = lat_deg * deg;
    elevation = std::asin(std::sin(lat) * std::sin(dec) + std::cos(lat) * std::cos(dec) * std::cos(hour_angle));
    azimuth = std::atan2(-std::sin(hour_angle), std::tan(dec) * std::cos(lat) - std::sin(lat) * std::cos(hour_angle));
    if (azimuth < 0.0)
        azimuth += 2.0 * kPi;
}

// Caller holds g_mutex. The drawn silhouette needs the cockpit view (the
// cloud shader casts it from the camera, which is then the aircraft); the
// shadow from the sun's shadow map works in any view and only needs the span.
void update_shadow(const ShadowVars &v)
{
    double azimuth = 0.0, elevation = 0.0;
    sun_position(v.year, v.day_of_year, v.zulu_s, v.lat, v.lon, azimuth, elevation);
    g_sun_elevation_deg = static_cast<float>(elevation * 180.0 / kPi);
    // The sim's clock dates the METARs. Set to another time, back or forward (live weather to yesterday's
    // historical, historical back to live, another hour of it), the weather is another: the newest report starts
    // over, and the anchor stations too, and the METARs are asked for again, as after a jump to another place.
    // Reports of the time before that still come in are stale: over an hour ahead of the clock (last month's,
    // haze::report_time), or, for haze::kClockMovedHoldS, hours older than it.
    const int64_t clock = haze::clock_minutes(v.year, v.day_of_year, v.zulu_s);
    if (clock >= 0 && g_clock_min >= 0 && std::abs(clock - g_clock_min) > 60)
    {
        // (the sim can wind its clock over a dozen frames, each an hour or two: logged once)
        if (g_clock_moved == 0 || GetTickCount64() - g_clock_moved > 5000)
            log("the sim's clock moved %lld min at once: the newest METAR report and the cloud anchor stations start "
                "over", static_cast<long long>(clock - g_clock_min));
        g_newest_report = -1;
        g_stations.restart();
        g_clock_jumped = true;
        g_clock_moved = GetTickCount64();
        g_haze_instant_until = g_clock_moved + kHazeInstantMs;
    }
    g_clock_min = clock;
    const bool cockpit = v.view_type >= 1.0 && v.view_type <= 3.0;
    double relative = std::remainder(v.heading_rad - azimuth, 2.0 * kPi);
    g_shadow.valid = v.span_ft > 0.0;
    g_shadow.cockpit = cockpit;
    g_shadow.heading_from_sun = static_cast<float>(relative);
    g_shadow.bank = static_cast<float>(-v.bank_rad);  // to right wing down positive
    g_shadow.span_m = static_cast<float>(v.span_ft * 0.3048);
    g_ozone_du = ozone::column_du(v.lat, v.day_of_year);
    if (!(std::abs(g_ozone_du - g_logged_ozone_du) < 5.0))
    {
        g_logged_ozone_du = g_ozone_du;
        log("ozone: %.0f DU (climatology at latitude %.1f, day %.0f of the year)", g_ozone_du, v.lat, v.day_of_year);
    }
    const double camera = v.camera_state * 100.0 + v.view_type;
    if (camera != g_logged_camera)
    {
        g_logged_camera = camera;
        log("camera state %.0f, view type %.0f: aircraft shadow on clouds %s", v.camera_state, v.view_type,
            cockpit ? "on (cockpit: the sun's shadow map, else the drawn silhouette)"
                    : "from the sun's shadow map only (not the cockpit view)");
        g_shadow_logged = 0;
    }
    if (cockpit && GetTickCount64() - g_shadow_logged > 60000)
    {
        g_shadow_logged = GetTickCount64();
        log("shadow: heading %.1f, sun azimuth %.1f elevation %.1f (UTC day %.0f %.0f s), heading - sun %.1f, "
            "bank %.1f (right down +), span %.1f m",
            v.heading_rad / kPi * 180.0, azimuth / kPi * 180.0, elevation / kPi * 180.0, v.day_of_year, v.zulu_s,
            relative / kPi * 180.0, -v.bank_rad / kPi * 180.0, g_shadow.span_m);
    }
}

static_assert(std::tuple_size_v<anchor::Haze> == std::size(kDriven));

// Caller holds g_mutex. The aircraft's haze: with the haze field, the
// stations' around it by distance (cloud_stations.h haze_at), else (and
// until a station counts) the nearest METAR's, at the terrain under it.
std::string recompute()
{
    const haze::Tunables t = haze::derive(g_inputs);
    g_target = anchor::haze_values(t);
    g_haze_stations = 0;
    anchor::Haze field = {};
    if (g_haze_field && g_have_ground)
        g_haze_stations = g_stations.haze_at(g_last_lat, g_last_lon, now_s(), field);
    if (g_haze_stations > 0)
        g_target = field;
    g_have_target = true;
    // (haze::AirMass order)
    static const char *const kinds[] = { "continental haze", "haze (HZ)", "smoke (FU)", "dust", "volcanic ash" };
    // the surface aerosol: haze_mapping.h's T3 + T4 = sigma / kStockMieExtinction, as drawn (T16)
    const double sigma = (g_haze_stations > 0 ? (field[2] + field[3]) * haze::kStockMieExtinction : t.sigma) * g_haze_strength;
    char from[64] = "";
    if (g_haze_stations > 1)
        snprintf(from, sizeof(from), " (+%zu)", g_haze_stations - 1);
    g_haze_visibility_km = static_cast<float>(3.0 / (sigma + haze::kRayleigh550));
    char summary[160];
    snprintf(summary, sizeof(summary), "%s%s: %s, visibility ~%.0f km, humidity %.0f%%", g_inputs.metar.icao.c_str(),
             from, kinds[static_cast<int>(t.air)], 3.0 / (sigma + haze::kRayleigh550), 100.0 * t.rh);
    g_summary = summary;
    std::string line = haze::describe(g_inputs, t);
    if (g_haze_stations > 0)
    {
        char tail[192];
        snprintf(tail, sizeof(tail), " | haze field from %zu station%s: T1 %.2f T2 %.2f T3 %.1f T4 %.1f T5 %.1f T6 %.2f "
                 "T9 %.2f T10 %.2f (vis ~%.0f km)", g_haze_stations, g_haze_stations == 1 ? "" : "s", field[0],
                 field[1], field[2], field[3], field[4], field[5], field[6], field[7],
                 3.0 / (sigma + haze::kRayleigh550));
        line += tail;
    }
    return line;
}

// Caller holds g_mutex. NAN without a METAR temperature. Without the station's
// elevation (not an airport, or not answered yet) the terrain under the
// aircraft stands in.
double freezing_level_locked()
{
    if (!g_inputs.metar.valid || !std::isfinite(g_inputs.metar.temp_c))
        return NAN;
    const double elevation = std::isfinite(g_station_elevation_m) ? g_station_elevation_m : g_inputs.ground_km * 1000.0;
    return elevation + g_inputs.metar.temp_c / kLapseRatePerKm * 1000.0;
}

// How fast a cloud's water grows with height (kg/m^3 per m) in saturated air rising at temperature t (K) and
// pressure p (Pa): rho (dr/dT Gamma_m - dr/dp rho g), r = eps e / (p - e) the saturation mixing ratio (e Bolton's),
// Gamma_m the moist-adiabatic lapse rate. (Within 1 % of integrating the ascent.)
double adiabatic_water_rate(double t, double p)
{
    constexpr double kRd = 287.04, kRv = 461.5, kCp = 1004.0, kG = 9.81, kLv = 2.501e6, kEps = kRd / kRv;
    const double tc = t - 273.15;
    const double e = 611.2 * std::exp(17.67 * tc / (tc + 243.5));
    const double de_dt = e * 17.67 * 243.5 / ((tc + 243.5) * (tc + 243.5));
    const double r = kEps * e / (p - e);
    const double rho = p / (kRd * t);
    const double gamma_m = kG * (1.0 + kLv * r / (kRd * t)) / (kCp + kLv * kLv * r * kEps / (kRd * t * t));
    const double k = kEps / ((p - e) * (p - e));  // (dr/de = eps p / (p - e)^2, dr/dp = -eps e / (p - e)^2)
    return rho * k * (p * de_dt * gamma_m - e * rho * kG);
}

// Caller holds g_mutex. The clouds' density by the day's temperature (cloud_water_factor).
double cloud_water_factor_locked()
{
    if (!g_inputs.metar.valid || !std::isfinite(g_inputs.metar.temp_c))
        return NAN;
    const double elevation = std::isfinite(g_station_elevation_m) ? g_station_elevation_m : g_inputs.ground_km * 1000.0;
    const double agl = anchor::fog_floor_agl_m(g_inputs.metar);
    const double base = elevation + std::clamp(std::isfinite(agl) ? agl : kCloudWaterBaseM, 0.0, 6000.0);
    const double t = 273.15 + g_inputs.metar.temp_c - kLapseRatePerKm * (base - elevation) / 1000.0;
    const double t_std = 288.15 - 6.5 * base / 1000.0;  // (the standard atmosphere's, which MSFS's profile follows)
    const double p = 101325.0 * std::pow(t_std / 288.15, 5.2559);
    const double ratio = adiabatic_water_rate(t, p) / adiabatic_water_rate(t_std, p);
    return ratio > 0.0 ? std::pow(ratio, 2.0 / 3.0) : NAN;
}

// Caller holds g_mutex. A METAR for the cloud anchoring's stations; a new
// station's position and elevation are asked for (facility data).
void anchor_metar(HANDLE sim, const haze::Metar &metar, double request_lat, double request_lon, bool at_aircraft)
{
    const double aircraft_lat = g_have_ground ? g_last_lat : NAN, aircraft_lon = g_have_ground ? g_last_lon : NAN;
    if (!g_stations.on_metar(metar, request_lat, request_lon, at_aircraft, g_inputs.ground_km * 1000.0,
                             g_inputs.local_hour, aircraft_lat, aircraft_lon, now_s()))
        return;
    const DWORD n = g_station_request_next++ % kStationRequests;
    g_station_requests[n] = metar.icao;
    SimConnect_RequestFacilityData(sim, kDefAirport, kReqStation0 + n, metar.icao.c_str());
}

// While the sim loads a flight it reports the aircraft at 0, 0, or at 0, 90
// for the first flight after it starts (the EFB app asks for that METAR too).
bool loading_position(double lat, double lon)
{
    return std::abs(lat) < 0.01 && (std::abs(lon) < 0.01 || std::abs(lon - 90.0) < 0.01);
}

// Caller holds g_mutex. Farther from the aircraft's last position than one
// position update can explain.
bool away_from_aircraft(double lat, double lon)
{
    return g_have_ground && (std::abs(lat - g_last_lat) > kJumpDeg || std::abs(lon - g_last_lon) > kJumpDeg);
}

// Caller holds g_mutex. A METAR the survey asked for (not the aircraft's).
bool surveyed(const haze::Metar &metar)
{
    for (const SurveyPoint &p : g_survey_sent)
        if (GetTickCount64() - p.sent < 180000 && std::abs(metar.request_lat - p.lat) < 1e-5 &&
            std::abs(metar.request_lon - p.lon) < 1e-5)
            return true;
    return false;
}

// Asks for the METAR nearest the next survey point.
void survey(HANDLE sim)
{
    double lat, lon, heading;
    {
        const std::lock_guard lock(g_mutex);
        if (!g_have_ground)
            return;
        lat = g_last_lat * kPi / 180.0;
        lon = g_last_lon * kPi / 180.0;
        heading = std::isfinite(g_heading_rad) ? g_heading_rad : 0.0;
    }
    const auto &point = kSurveyPoints[g_survey_next % std::size(kSurveyPoints)];
    const double bearing = heading + point.bearing_deg * kPi / 180.0, delta = point.km / 6371.0;
    const double lat2 = std::asin(std::sin(lat) * std::cos(delta) + std::cos(lat) * std::sin(delta) * std::cos(bearing));
    const double lon2 = lon + std::atan2(std::sin(bearing) * std::sin(delta) * std::cos(lat),
                                         std::cos(delta) - std::sin(lat) * std::sin(lat2));
    SurveyPoint p;
    p.lat = std::round(lat2 * 180.0 / kPi * 1e6) * 1e-6;
    p.lon = std::round(std::remainder(lon2 * 180.0 / kPi, 360.0) * 1e6) * 1e-6;
    p.sent = GetTickCount64();
    char body[96];
    snprintf(body, sizeof(body), "{\"lat\":%.6f,\"lon\":%.6f}", p.lat, p.lon);
    {
        const std::lock_guard lock(g_mutex);
        g_survey_sent[g_survey_next % g_survey_sent.size()] = p;
        ++g_survey_next;
    }
    SimConnect_CallCommBusEvent(sim, kRequestEvent, SIMCONNECT_COMM_BUS_BROADCAST_TO_JS,
                                static_cast<DWORD>(strlen(body) + 1), body);
}

// Caller holds g_mutex. The clouds' density by the day's temperature, when it changes by 2 % or more.
void log_cloud_water()
{
    const double f = cloud_water_factor_locked();
    if (!std::isfinite(f) || (std::isfinite(g_logged_cloud_water) && std::abs(f - g_logged_cloud_water) < 0.02))
        return;
    g_logged_cloud_water = f;
    const double agl = anchor::fog_floor_agl_m(g_inputs.metar);
    log("clouds' density x%.2f for the day's temperature: %.0f C at %s, at %s %.0f m above it", f,
        g_inputs.metar.temp_c, g_inputs.metar.icao.c_str(), std::isfinite(agl) ? "its cloud base" : "a base",
        std::isfinite(agl) ? agl : kCloudWaterBaseM);
}

// Caller holds g_mutex. (And the clouds' density by the day's temperature: the same METAR's.)
void log_freezing_level()
{
    log_cloud_water();
    const double level = freezing_level_locked();
    if (!std::isfinite(level) || (std::isfinite(g_logged_freezing_m) && std::abs(level - g_logged_freezing_m) < 100.0))
        return;
    g_logged_freezing_m = level;
    if (std::isfinite(g_station_elevation_m))
        log("radar freezing level %.0f m: %.0f C at %s (elevation %.0f m), %.1f C/km", level, g_inputs.metar.temp_c,
            g_inputs.metar.icao.c_str(), g_station_elevation_m, kLapseRatePerKm);
    else
        log("radar freezing level %.0f m: %.0f C at %s, from the terrain under the aircraft (%.0f m; station elevation "
            "unknown), %.1f C/km", level, g_inputs.metar.temp_c, g_inputs.metar.icao.c_str(),
            g_inputs.ground_km * 1000.0, kLapseRatePerKm);
}

double knob_tilt_deg(double position)
{
    return (position - kTiltCentre) * kTiltDegPerUnit;
}

// Caller holds g_mutex. Logs knob moves of 2 units or more (about 0.6 deg).
void log_radar_knobs()
{
    const double *now = &g_knobs.tilt_l, *logged = &g_logged_knobs.tilt_l;
    bool moved = false;
    for (size_t i = 0; i < std::size(kRadarKnobVars); ++i)
        moved |= std::abs(now[i] - logged[i]) >= 2.0;
    if (!moved)
        return;
    g_logged_knobs = g_knobs;
    log("PMDG 737 WXR knobs%s: tilt L %.1f (%+.1f deg) R %.1f (%+.1f deg), gain L %.1f R %.1f",
        g_pmdg737 ? "" : " (not a PMDG 737: unused)", g_knobs.tilt_l, knob_tilt_deg(g_knobs.tilt_l), g_knobs.tilt_r,
        knob_tilt_deg(g_knobs.tilt_r), g_knobs.gain_l, g_knobs.gain_r);
}

// Caller holds g_mutex.
void set_aircraft(const char *path)
{
    std::string lower(path);
    std::transform(lower.begin(), lower.end(), lower.begin(), [](unsigned char c) { return char(std::tolower(c)); });
    const bool pmdg737 = lower.find("pmdg") != std::string::npos && lower.find("737") != std::string::npos;
    if (pmdg737 != g_pmdg737 || !g_have_knobs)
        log("aircraft %s: %s", path, pmdg737 ? "PMDG 737, the radar model follows its tilt knob" : "not a PMDG 737");
    g_pmdg737 = pmdg737;
}

void request_metar(HANDLE sim)
{
    static const char body[] = "{}";  // the aircraft position
    SimConnect_CallCommBusEvent(sim, kRequestEvent, SIMCONNECT_COMM_BUS_BROADCAST_TO_JS, sizeof(body), body);
}

// The sim's and the engine's reports don't mix: report times differ (Active
// Sky's historic mode), and the stations would blend both weathers.
void engine_switched()
{
    const std::lock_guard lock(g_mutex);
    g_newest_report = -1;
    g_stations.restart();
    g_held_metar.valid = false;
    g_jumped = true;  // the aircraft's METAR from the new source now
}

// Caller holds g_mutex. The METAR nearest the aircraft: the haze, the
// freezing level and the first anchor station.
void use_metar(HANDLE sim, const haze::Metar &metar, std::string &last_metar, ULONGLONG &last_logged)
{
    g_inputs.metar = metar;
    // where the METAR was requested (the app's message says; else the aircraft now)
    g_metar_lat = std::isfinite(metar.request_lat) ? metar.request_lat : g_last_lat;
    g_metar_lon = std::isfinite(metar.request_lon) ? metar.request_lon : g_last_lon;
    if (metar.icao != g_station)  // new station: ask for its position and elevation
    {
        g_station = metar.icao;
        g_station_elevation_m = g_station_lat = g_station_lon = NAN;
        SimConnect_RequestFacilityData(sim, kDefAirport, kReqAirport, metar.icao.c_str());
    }
    log_freezing_level();
    anchor_metar(sim, metar, g_metar_lat, g_metar_lon, true);
    const std::string line = recompute();
    if (metar.raw != last_metar)
    {
        last_metar = metar.raw;
        last_logged = GetTickCount64();
        log("%s | %s%s%s", line.c_str(), metar.depicted ? g_engine.name() : "", metar.depicted ? ": " : "",
            metar.raw.c_str());
    }
}

// Returns false when the sim quit.
bool dispatch(HANDLE sim, std::string &partial, std::string &last_metar, ULONGLONG &last_logged)
{
    SIMCONNECT_RECV *msg = nullptr;
    DWORD size = 0;
    while (SUCCEEDED(SimConnect_GetNextDispatch(sim, &msg, &size)))
    {
        switch (msg->dwID)
        {
        case SIMCONNECT_RECV_ID_SIMOBJECT_DATA:
        {
            const auto *data = static_cast<SIMCONNECT_RECV_SIMOBJECT_DATA *>(msg);
            if (data->dwRequestID == kReqRadar)
            {
                RadarKnobs knobs = {};
                const size_t offset = offsetof(SIMCONNECT_RECV_SIMOBJECT_DATA, dwData);
                memcpy(&knobs, &data->dwData, std::min(sizeof(knobs), size > offset ? size - offset : 0));
                const std::lock_guard lock(g_mutex);
                g_knobs = knobs;
                g_have_knobs = true;
                log_radar_knobs();
                break;
            }
            if (data->dwRequestID == kReqShadow)
            {
                ShadowVars v = {};
                const size_t offset = offsetof(SIMCONNECT_RECV_SIMOBJECT_DATA, dwData);
                const size_t got = size > offset ? size - offset : 0;
                memcpy(&v, &data->dwData, std::min(sizeof(v), got));
                const std::lock_guard lock(g_mutex);
                if (got >= sizeof(double))
                    g_heading_rad = v.heading_rad;
                if (got >= sizeof(v))  // all of it, or no shadow
                    update_shadow(v);
                else
                    g_shadow.valid = false;
                break;
            }
            if (data->dwRequestID != kReqAircraft)
                break;
            // Copy only what arrived: a SimVar the sim rejects shortens the data.
            AircraftVars v = { 0.0, 12.0 * 3600.0 };
            v.sim_time_s = NAN;
            const size_t offset = offsetof(SIMCONNECT_RECV_SIMOBJECT_DATA, dwData);
            memcpy(&v, &data->dwData, std::min(sizeof(v), size > offset ? size - offset : 0));
            std::string line;
            {
                const std::lock_guard lock(g_mutex);
                if (loading_position(v.lat, v.lon))
                {
                    if (!g_loading)
                        log("the sim reports the aircraft at %.0f, %.0f (loading a flight): ignored until it's placed",
                            v.lat, v.lon);
                    g_loading = true;
                    break;
                }
                g_loading = false;
                // Terrain under the aircraft, smoothed at cruise so valleys and peaks
                // don't move the layer, but taken as is near the ground and after a
                // jump (new flight, slew, teleport): the menu sits at sea level, and
                // easing from there put Esfahan's layer 1 km underground.
                const double ground_km = v.ground_m * 0.001;
                const bool jumped = away_from_aircraft(v.lat, v.lon);
                const bool near_ground = v.agl_m < 300.0;
                // (the sim's simulation clock stops in the full pause and the Esc menu's: running, the pause is over,
                // though the sim didn't say. It runs on in the active pause, and the UTC in all of them.)
                if (g_pause_from != 0 && (g_pause_flags & 4) == 0 && std::isfinite(v.sim_time_s))
                {
                    if (!std::isfinite(g_pause_sim_s))
                        g_pause_sim_s = v.sim_time_s;
                    else if (std::abs(v.sim_time_s - g_pause_sim_s) > 1.0)
                        set_pause(0, "the sim's simulation clock runs, though the sim didn't say the pause was over");
                }
                if (jumped)
                {
                    log("the aircraft moved %.1f, %.1f deg at once: cloud anchor stations cleared", v.lat - g_last_lat,
                        v.lon - g_last_lon);
                    g_stations.restart();
                    g_newest_report = -1;
                    g_jumped = true;
                    g_haze_instant_until = GetTickCount64() + kHazeInstantMs;
                }
                const double before = g_inputs.ground_km;
                g_inputs.ground_km = g_have_ground && !jumped && !near_ground
                    ? g_inputs.ground_km + (ground_km - g_inputs.ground_km) * (10.0 / kGroundSmoothingSeconds)
                    : ground_km;
                g_have_ground = true;
                g_last_lat = v.lat;
                g_last_lon = v.lon;
                g_inputs.local_hour = v.local_time_s / 3600.0;
                if (g_held_metar.valid && !away_from_aircraft(g_held_metar.request_lat, g_held_metar.request_lon))
                {
                    const haze::Metar held = g_held_metar;
                    g_held_metar.valid = false;
                    use_metar(sim, held, last_metar, last_logged);
                }
                else if (g_held_metar.valid && GetTickCount64() - g_held_since > kHoldMetarMs)
                {
                    log("METAR %s dropped: the aircraft didn't get to %.2f, %.2f", g_held_metar.icao.c_str(),
                        g_held_metar.request_lat, g_held_metar.request_lon);
                    g_held_metar.valid = false;
                }
                if (g_inputs.metar.valid)
                {
                    line = recompute();
                    // Log every 10 min (the day cycle moves the layer) and when the terrain moved it.
                    if (GetTickCount64() - last_logged > 600000 || std::abs(g_inputs.ground_km - before) > 0.2)
                    {
                        last_logged = GetTickCount64();
                        log("%s", line.c_str());
                    }
                }
            }
            break;
        }
        case SIMCONNECT_RECV_ID_SYSTEM_STATE:
        {
            const auto *state = static_cast<SIMCONNECT_RECV_SYSTEM_STATE *>(msg);
            if (state->dwRequestID == kReqAircraftPath)
            {
                const std::lock_guard lock(g_mutex);
                set_aircraft(state->szString);
            }
            break;
        }
        case SIMCONNECT_RECV_ID_EVENT:
        {
            const auto *event = static_cast<SIMCONNECT_RECV_EVENT *>(msg);
            if (event->uEventID == kEvtPause)
            {
                const std::lock_guard lock(g_mutex);
                set_pause(event->dwData, "Pause_EX1");
            }
            break;
        }
        case SIMCONNECT_RECV_ID_EVENT_FILENAME:
        {
            const auto *event = static_cast<SIMCONNECT_RECV_EVENT_FILENAME *>(msg);
            if (event->uEventID == kEvtAircraftLoaded)
            {
                const std::lock_guard lock(g_mutex);
                set_aircraft(event->szFileName);
            }
            break;
        }
        case SIMCONNECT_RECV_ID_FACILITY_DATA:
        {
            const auto *data = static_cast<SIMCONNECT_RECV_FACILITY_DATA *>(msg);
            const bool anchor_station = data->UserRequestId >= kReqStation0 &&
                                        data->UserRequestId < kReqStation0 + kStationRequests;
            if ((data->UserRequestId != kReqAirport && !anchor_station) || data->Type != SIMCONNECT_FACILITY_DATA_AIRPORT)
                break;
            double fields[3];  // the definition's fields: latitude, longitude (deg), altitude (m)
            memcpy(fields, &data->Data, sizeof(fields));
            const std::lock_guard lock(g_mutex);
            if (anchor_station)
            {
                g_stations.on_position(g_station_requests[data->UserRequestId - kReqStation0], fields[0], fields[1],
                                       fields[2], now_s());
                break;
            }
            g_station_lat = fields[0];
            g_station_lon = fields[1];
            g_station_elevation_m = fields[2];
            log_freezing_level();
            g_stations.on_position(g_station, fields[0], fields[1], fields[2], now_s());
            break;
        }
        case SIMCONNECT_RECV_ID_COMM_BUS:
        {
            const auto *bus = static_cast<SIMCONNECT_RECV_COMM_BUS *>(msg);
            if (bus->uEventID == kEvtSettings)
            {
                static std::string settings_partial;  // (this thread only)
                settings_partial += bus->rgData;
                if (bus->dwEntryNumber + 1 >= bus->dwOutOf)
                    settings::on_message(std::exchange(settings_partial, {}));
                break;
            }
            if (bus->uEventID != kEvtMetar)
                break;
            partial += bus->rgData;  // large messages arrive in chunks
            if (bus->dwEntryNumber + 1 < bus->dwOutOf)
                break;
            haze::Metar metar;
            try
            {
                metar = haze::parse_metar_json(partial);
            }
            catch (const std::exception &e)
            {
                log("unreadable METAR message (%s): %.200s", e.what(), partial.c_str());
            }
            partial.clear();
            if (!metar.valid)
                break;
            if (g_engine.injecting() && !loading_position(metar.request_lat, metar.request_lon))
            {
                std::optional<haze::Metar> d = g_engine.depict(metar);
                if (!d)
                    break;
                metar = std::move(*d);
            }
            const std::lock_guard lock(g_mutex);
            const bool asked_at = std::isfinite(metar.request_lat) && std::isfinite(metar.request_lon);
            if (asked_at && loading_position(metar.request_lat, metar.request_lon))
            {
                log("METAR %s asked for at %.0f, %.0f (the sim loading a flight): ignored", metar.icao.c_str(),
                    metar.request_lat, metar.request_lon);
                break;
            }
            // A report much older than the newest one: a station that stopped reporting; or much older than the
            // sim's clock. Dated by the sim's clock (haze::report_time); before it's known, none is stale.
            metar.report_time = haze::report_time(metar.report_min, g_clock_min);
            if (metar.report_time >= 0 && g_clock_moved != 0 &&
                GetTickCount64() - g_clock_moved < ULONGLONG(haze::kClockMovedHoldS * 1000.0) &&
                g_clock_min - metar.report_time > haze::kStaleReportMin)
            {
                log("METAR %s is %d h older than the sim's clock, which just moved: the time before's, ignored | %s",
                    metar.icao.c_str(), static_cast<int>((g_clock_min - metar.report_time) / 60), metar.raw.c_str());
                break;
            }
            if (metar.report_time >= 0)
            {
                const bool ancient = g_clock_min - metar.report_time > haze::kReportMaxAgeMin;
                if (!ancient)
                    g_newest_report = std::max(g_newest_report, metar.report_time);
                const int64_t age = ancient ? g_clock_min - metar.report_time : g_newest_report - metar.report_time;
                if (ancient || age > haze::kStaleReportMin)
                {
                    if (metar.raw != g_stale_logged)
                        log("METAR %s is %d h older than the %s: stale, ignored | %s", metar.icao.c_str(),
                            static_cast<int>(age / 60), ancient ? "sim's clock" : "newest report", metar.raw.c_str());
                    g_stale_logged = metar.raw;
                    break;
                }
            }
            if (surveyed(metar))  // only for the cloud anchoring
            {
                anchor_metar(sim, metar, metar.request_lat, metar.request_lon, false);
                break;
            }
            if (asked_at && away_from_aircraft(metar.request_lat, metar.request_lon))
            {
                // After a jump the app can answer before the next position update shows it.
                g_held_metar = metar;
                g_held_since = GetTickCount64();
                log("METAR %s asked for at %.2f, %.2f, away from the aircraft: held until the aircraft's position "
                    "gets there", metar.icao.c_str(), metar.request_lat, metar.request_lon);
                break;
            }
            use_metar(sim, metar, last_metar, last_logged);
            break;
        }
        case SIMCONNECT_RECV_ID_EXCEPTION:
        {
            const auto *ex = static_cast<SIMCONNECT_RECV_EXCEPTION *>(msg);
            log("SimConnect exception %lu (send id %lu, parameter %ld)", ex->dwException, ex->dwSendID,
                static_cast<long>(ex->dwIndex));
            break;
        }
        case SIMCONNECT_RECV_ID_QUIT:
            return false;
        default:
            break;
        }
    }
    return true;
}

void run_loop();

// Thread entry: nothing may escape a thread inside the sim's process.
void run()
{
    try
    {
        run_loop();
    }
    catch (const std::exception &e)
    {
        log("weather feed stopped by an error: %s", e.what());
    }
    catch (...)
    {
        log("weather feed stopped by an unknown error");
    }
    g_finished = true;
}

void run_loop()
{
    bool waiting_logged = false;
    while (!g_stop)
    {
        HANDLE sim = nullptr;
        if (FAILED(SimConnect_Open(&sim, "AtmosphereMod weather feed", nullptr, 0, nullptr, 0)))
        {
            if (!waiting_logged)
                log("waiting for SimConnect");
            waiting_logged = true;
            for (int i = 0; i < 50 && !g_stop; ++i)
                Sleep(100);
            continue;
        }
        waiting_logged = false;
        log("connected; waiting for METARs from the AtmosphereMod EFB app");
        for (const auto &v : kAircraftVars)
            SimConnect_AddToDataDefinition(sim, kDefAircraft, v.name, v.units);
        SimConnect_RequestDataOnSimObject(sim, kReqAircraft, kDefAircraft, SIMCONNECT_OBJECT_ID_USER,
                                          SIMCONNECT_PERIOD_SECOND, SIMCONNECT_DATA_REQUEST_FLAG_DEFAULT, 0, 9);
        SimConnect_SubscribeToCommBusEvent(sim, kEvtMetar, kMetarEvent);
        SimConnect_SubscribeToCommBusEvent(sim, kEvtSettings, settings::kSettingsEvent);
        SimConnect_AddToFacilityDefinition(sim, kDefAirport, "OPEN AIRPORT");
        SimConnect_AddToFacilityDefinition(sim, kDefAirport, "LATITUDE");
        SimConnect_AddToFacilityDefinition(sim, kDefAirport, "LONGITUDE");
        SimConnect_AddToFacilityDefinition(sim, kDefAirport, "ALTITUDE");
        SimConnect_AddToFacilityDefinition(sim, kDefAirport, "CLOSE AIRPORT");
        {
            const std::lock_guard lock(g_mutex);
            g_station.clear();  // request the elevation again on this connection
            g_have_knobs = false;
            g_stations.restart();
            g_newest_report = -1;
        }
        // The radar panel knobs (sent when they change) and which aircraft is loaded.
        for (const char *var : kRadarKnobVars)
            SimConnect_AddToDataDefinition(sim, kDefRadar, var, "number");
        SimConnect_RequestDataOnSimObject(sim, kReqRadar, kDefRadar, SIMCONNECT_OBJECT_ID_USER,
                                          SIMCONNECT_PERIOD_VISUAL_FRAME, SIMCONNECT_DATA_REQUEST_FLAG_CHANGED);
        SimConnect_SubscribeToSystemEvent(sim, kEvtAircraftLoaded, "AircraftLoaded");
        SimConnect_RequestSystemState(sim, kReqAircraftPath, "AircraftLoaded");
        // The aircraft's shadow on clouds: attitude, span, UTC and camera, every frame.
        for (const auto &v : kShadowVars)
            SimConnect_AddToDataDefinition(sim, kDefShadow, v.name, v.units);
        SimConnect_RequestDataOnSimObject(sim, kReqShadow, kDefShadow, SIMCONNECT_OBJECT_ID_USER,
                                          SIMCONNECT_PERIOD_VISUAL_FRAME, SIMCONNECT_DATA_REQUEST_FLAG_DEFAULT);
        {
            const std::lock_guard lock(g_mutex);
            g_shadow.valid = false;
            g_logged_camera = -1.0;
            g_held_metar.valid = false;
            g_loading = false;
            set_pause(0, "connected");
        }
        // A developer's: the sim's pause, as it changes (and at once as it is); the pause hotkey's event.
        if (g_developer)
        {
            SimConnect_SubscribeToSystemEvent(sim, kEvtPause, "Pause_EX1");
            SimConnect_MapClientEventToSimEvent(sim, kEvtPauseSet, "PAUSE_SET");
        }
        g_pause_toggle = false;

        std::string partial, last_metar;
        ULONGLONG last_logged = 0, next_request = GetTickCount64() + 5000, next_survey = next_request + 5000;
        ULONGLONG second_request = 0;  // (after the sim's clock moved)
        size_t burst = 0;              // survey points still to ask for 1 s apart (after a jump)
        bool connected = true;
        while (!g_stop && connected)
        {
            connected = dispatch(sim, partial, last_metar, last_logged);
            int64_t clock_min = -1;
            {
                const std::lock_guard lock(g_mutex);
                clock_min = g_clock_min;
            }
            if (g_engine.poll(clock_min))
                engine_switched();
            g_feeding_engine.store(g_engine.injecting() ? g_engine.name() : nullptr, std::memory_order_relaxed);
            if (g_jumped.exchange(false))
            {
                next_request = next_survey = GetTickCount64();
                burst = std::size(kSurveyPoints);
            }
            // After the sim's clock moved: in 3 s, when the sim has the other time's weather (asked at once, LOWI
            // still answered with the time before's), and again at 10 s.
            if (g_clock_jumped.exchange(false))
            {
                next_request = next_survey = GetTickCount64() + 3000;
                second_request = GetTickCount64() + 10000;
                burst = std::size(kSurveyPoints);
            }
            if (second_request != 0 && GetTickCount64() >= second_request)
            {
                request_metar(sim);
                second_request = 0;
            }
            if (GetTickCount64() >= next_request)
            {
                request_metar(sim);
                next_request = GetTickCount64() + 60000;
            }
            if (GetTickCount64() >= next_survey)
            {
                survey(sim);
                burst -= burst > 0 ? 1 : 0;
                next_survey = GetTickCount64() + (burst > 0 ? kSurveyBurstMs : kSurveyIntervalMs);
            }
            // The pause hotkey: the full pause on, or off while the sim is paused (MSFS 2024's Toggle Pause key,
            // PAUSE_TOGGLE, no longer pauses; PAUSE_SET does).
            if (g_pause_toggle.exchange(false) && g_developer)
            {
                const DWORD on = (g_pause_flags & kPauseFlags) != 0 ? 0 : 1;
                SimConnect_TransmitClientEvent(sim, SIMCONNECT_OBJECT_ID_USER, kEvtPauseSet, on,
                                               SIMCONNECT_GROUP_PRIORITY_HIGHEST,
                                               SIMCONNECT_EVENT_FLAG_GROUPID_IS_PRIORITY);
                log("pause hotkey: PAUSE_SET %lu", on);
            }
            if (const auto state = settings::to_send())
                SimConnect_CallCommBusEvent(sim, settings::kStateEvent, SIMCONNECT_COMM_BUS_BROADCAST_TO_JS,
                                            static_cast<DWORD>(state->size() + 1), state->c_str());
            Sleep(50);  // (settings from the EFB app's sliders apply within a frame or two of arriving)
        }
        SimConnect_Close(sim);
        {
            const std::lock_guard lock(g_mutex);
            g_shadow.valid = false;
        }
        log(connected ? "stopped" : "the sim quit");
        if (!connected)
            break;
    }
}
} // namespace

void start(const std::filesystem::path &log_dir, bool developer)
{
    if (!g_finished)
        return;
    g_developer = developer;
    g_log = _wfsopen((log_dir / "weather.log").c_str(), L"a", _SH_DENYNO);  // readable while running
    log("weather feed starting");
    g_stop = false;
    g_finished = false;
    g_thread = std::thread(run);
}

void stop()
{
    if (!g_thread.joinable())
        return;
    g_stop = true;
    // Joining could deadlock if this runs under the loader lock (DLL unload),
    // so wait a bounded time and leave the thread to the process otherwise.
    for (int i = 0; i < 20 && !g_finished; ++i)
        Sleep(50);
    if (g_finished)
        g_thread.join();
    else
        g_thread.detach();
}

AircraftShadow aircraft_shadow()
{
    const std::lock_guard lock(g_mutex);
    return g_shadow;
}

AircraftRadar aircraft_radar()
{
    const std::lock_guard lock(g_mutex);
    AircraftRadar r;
    r.valid = g_pmdg737 && g_have_knobs;
    r.tilt_position = g_knobs.tilt_l;
    r.tilt_deg = static_cast<float>(knob_tilt_deg(g_knobs.tilt_l));
    return r;
}

static_assert(kAnchorTableBytes == anchor::kTableBytes);

size_t cloud_anchor_table(std::array<uint8_t, kAnchorTableBytes> &out)
{
    const std::lock_guard lock(g_mutex);
    const double now = now_s();
    g_stations.tick(g_have_ground ? g_last_lat : NAN, g_have_ground ? g_last_lon : NAN, now,
                    g_have_ground ? g_inputs.local_hour : NAN, g_newest_report);
    // (the cloud density's floor at the aircraft, logged when its rule or station changes, or it moves 50 m)
    anchor::DensityFloor floor;
    if (g_have_ground)
        floor = g_stations.density_floor_at(g_last_lat, g_last_lon, now, g_inputs.ground_km * 1000.0, g_ground_clear_m);
    static bool logged = false;
    static int logged_rule = -1;
    static std::string logged_icao;
    static double logged_m = NAN;
    if (!logged || int(floor.rule) != logged_rule || floor.icao != logged_icao ||
        std::isfinite(floor.floor_m) != std::isfinite(logged_m) ||
        (std::isfinite(floor.floor_m) && std::abs(floor.floor_m - logged_m) >= 50.0))
    {
        logged = true;
        logged_rule = int(floor.rule);
        logged_icao = floor.icao;
        logged_m = floor.floor_m;
        const double ground_m = g_inputs.ground_km * 1000.0;
        if (!std::isfinite(floor.floor_m))
            log("cloud density floor: none yet (the ground under the aircraft isn't known): the sim's clouds");
        else if (floor.rule == anchor::DensityFloor::fog)
            log("cloud density floor: from the ground (%.0f m MSL), full %.0f m above it (%s reports fog or an obscured "
                "sky)", floor.floor_m, floor.fade_m, floor.icao.c_str());
        else if (floor.rule == anchor::DensityFloor::low_deck)
            log("cloud density floor: %.0f m MSL, %.0f m above the ground (%s's low broken or overcast layer)",
                floor.floor_m, floor.floor_m - ground_m, floor.icao.c_str());
        else if (floor.rule == anchor::DensityFloor::reported)
            log("cloud density floor: %.0f m MSL, %.0f m above the ground (%s's reported cloud base or vertical "
                "visibility)", floor.floor_m, floor.floor_m - ground_m, floor.icao.c_str());
        else
            log("cloud density floor: %.0f m MSL, %.0f m above the ground (no higher cloud base reported within %.0f km)",
                floor.floor_m, floor.floor_m - ground_m, anchor::kFogFloorKm);
    }
    // (the haze rows only once the add-on's own values are the weather's too)
    g_stations.table(now, out.data(), g_haze_field && g_have_blend && g_have_target ? &g_haze_blend : nullptr,
                     g_have_ground ? &floor : nullptr);
    return g_stations.in_use();
}

void set_ground_clear(float metres)
{
    const std::lock_guard lock(g_mutex);
    g_ground_clear_m = std::clamp(double(metres), 0.0, 2000.0);
}

void set_haze_field(bool on)
{
    if (g_haze_field.exchange(on) != on)
        log(on ? "haze field on (T15): the haze from all the stations around"
               : "haze field off (T15 = 0): the haze from the nearest METAR only");
}

void set_haze_strength(float strength)
{
    strength = std::clamp(strength, 0.0f, 2.0f);
    if (g_haze_strength.exchange(strength) == strength)
        return;
    const std::lock_guard lock(g_mutex);
    log("haze strength %.0f%% (T16)", 100.0f * strength);
    if (g_have_target)
        recompute();  // (for the visibility in the app's weather line)
}

float haze_strength()
{
    return g_haze_strength;
}

bool haze_field()
{
    return g_haze_field;
}

void toggle_pause()
{
    g_pause_toggle = true;
}

bool sim_paused()
{
    return (g_pause_flags.load(std::memory_order_relaxed) & kPauseFlags) != 0;
}

float freezing_level_m()
{
    const std::lock_guard lock(g_mutex);
    return static_cast<float>(freezing_level_locked());
}

float cloud_water_factor()
{
    const std::lock_guard lock(g_mutex);
    return static_cast<float>(cloud_water_factor_locked());
}

float sun_elevation_deg()
{
    const std::lock_guard lock(g_mutex);
    return g_sun_elevation_deg;
}

float haze_visibility_km()
{
    const std::lock_guard lock(g_mutex);
    return g_haze_visibility_km;
}

float ozone_du()
{
    const std::lock_guard lock(g_mutex);
    return static_cast<float>(g_ozone_du);
}

std::string summary()
{
    const std::lock_guard lock(g_mutex);
    return g_summary;
}

std::string metar_source()
{
    const char *name = g_feeding_engine.load(std::memory_order_relaxed);
    return name ? name : "";
}

std::array<float, kTunableCount> apply(const std::array<float, kTunableCount> &ini, float dt_seconds)
{
    std::array<float, std::size(kDriven)> target;
    {
        const std::lock_guard lock(g_mutex);
        for (size_t i = 0; i < std::size(kDriven); ++i)
            g_haze_blend.ini[i] = ini[kDriven[i]];
        g_haze_blend.mix = std::clamp(ini[13], 0.0f, 1.0f);
        g_haze_blend.strength = g_haze_strength;
        g_have_blend = true;
        if (!g_have_target)
            return ini;
        target = g_target;
    }
    // (at once for a while after a jump in place or time: kHazeInstantMs)
    // (none while the sim is paused, as the weather's clock)
    const bool instant = GetTickCount64() < g_haze_instant_until.load(std::memory_order_relaxed);
    const bool paused = (g_pause_flags.load(std::memory_order_relaxed) & kPauseFlags) != 0;
    const float k = g_smoothed_valid && !instant
                        ? (paused ? 0.0f : 1.0f - std::exp(-std::max(dt_seconds, 0.0f) / kSmoothingSeconds))
                        : 1.0f;
    for (size_t i = 0; i < target.size(); ++i)
        g_smoothed[i] += (target[i] - g_smoothed[i]) * k;
    g_smoothed_valid = true;

    // (after the smoothing: the slider acts at once)
    const anchor::Haze scaled = anchor::scaled_haze(g_smoothed, g_haze_strength);
    const float mix = std::clamp(ini[13], 0.0f, 1.0f);
    std::array<float, kTunableCount> out = ini;
    for (size_t i = 0; i < std::size(kDriven); ++i)
    {
        float weather = scaled[i];
        // T9 (g, the forward glare) stays the user's: the weather adds its
        // type and humidity offsets to it instead of replacing it.
        if (kDriven[i] == 9 && ini[9] > 0.0f)
            weather = std::clamp(ini[9] + (weather - static_cast<float>(haze::kReferenceG)), 0.0f, 0.95f);
        out[kDriven[i]] = ini[kDriven[i]] + (weather - ini[kDriven[i]]) * mix;
    }
    return out;
}
} // namespace weather
