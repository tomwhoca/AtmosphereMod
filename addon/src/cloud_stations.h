// METAR anchoring across stations: the METAR stations
// the weather feed has heard from (the aircraft's nearest, the ones it passed,
// the ones ahead it surveys), each faded in when it arrives, out when left far
// behind, and crossfaded from one METAR to the next, written as the table the
// patched ch_cloudDensity reads from the debug buffer (tools/patch_dxil.py
// ANCHOR_TABLE). Where stations' areas overlap the generator blends them by
// distance, so the clouds change gradually from one station to the next
// instead of all at once when the nearest station changes.
//
// The haze comes from the same stations: each one's haze (haze_mapping.h, at
// its elevation) follows its METARs with the same crossfade and goes into the
// table after the rows, and the patched atmosphere passes weigh the stations
// by inverse distance at every sample of their marches (tools/patch_dxil.py
// HAZE_ROWS), so each part of the view gets the haze of the stations near it.
// haze_at is the same weighting at one point (the aircraft's own values).
//
// Not thread-safe: the weather feed calls it under its mutex.

#pragma once

#include "cloud_anchor.h"

#include <cstring>
#include <functional>
#include <string>
#include <unordered_map>
#include <utility>

namespace anchor
{
constexpr size_t kStations = 8;               // patch_dxil.py ANCHOR_STATIONS
constexpr uint32_t kTableMagic = 0x52484341;  // ANCHOR_MAGIC ('ACHR')
// The haze rows (patch_dxil.py HAZE_ROWS), after the stations' rows: two
// float4 per station, (T1, T3, T4, T5) and (T6, T10, counts, 0), blended into
// tunables.ini's by T13; counts is 0 for a station whose METAR has no
// visibility (its haze would be a guess from humidity). Header word 3 is
// kHazeMagic while they're written.
constexpr size_t kHazeOffset = 16 + 16 * kStations * (1 + kSlices);
constexpr size_t kHazeRowBytes = 32;
constexpr uint32_t kHazeMagic = 0x455A4148;  // 'HAZE' (patch_dxil.py HAZE_MAGIC)
// The cloud density's floor (patch_dxil.py FOG_FLOOR), after the haze rows:
// float floor (m MSL), uint kFogFloorMagic, float fade (m: the density fades in
// from the floor over this far up), float ground floor (m MSL: the least floor
// with layer weather, whose own floor the generator writes), written while the
// ground under the aircraft is known (density_floor_at). The weather volume's
// slices are 80-110 m thick near the ground, so a low deck can start well below
// its reported base (OVC004 at EDDF: ~30 m above the field), and the sim draws
// mist as a cloud layer on the ground: below the floor clouds stay as the sim
// draws them.
constexpr size_t kFogFloorOffset = kHazeOffset + kHazeRowBytes * kStations;
constexpr uint32_t kFogFloorMagic = 0x524F4C46;  // 'FLOR' (patch_dxil.py FOG_FLOOR_MAGIC)
constexpr double kFogFloorKm = 50.0;              // only from a station this near the aircraft
// Never on the ground (14 Dec 2026; issue 73 and reports with live weather: a
// mist layer on the ground with a cloud's density, wherever the floor was
// missing or below the ground): the floor is at least this far above the
// ground under the aircraft (tunables.ini C48, developers), and a reported
// base only counts above that ...
constexpr double kGroundClearM = 150.0;
constexpr double kFloorFadeM = 30.0;              // (patch_dxil.py NEAR_FOG_FLOOR_FADE_M)
// ... except with a clear report from the aircraft's own station: the nearest
// one, within kOwnStationKm and with its elevation within kOwnStationDzM of the
// ground under the aircraft, the sim's own report (not a weather engine's
// depicted one), not a stale one. Fog (FG with a visibility below
// kFogVisM) or an obscured sky (VV): the density fades in from the ground up
// to the clearance. A BKN or OVC base below the clearance: from that base.
constexpr double kOwnStationKm = 15.0;
constexpr double kOwnStationDzM = 50.0;
constexpr double kFogVisM = 1000.0;

// The cloud density's floor at the aircraft (StationSet::density_floor_at).
struct DensityFloor
{
    enum Rule { ground, reported, fog, low_deck };
    double floor_m = NAN;         // the density fades in from here (m MSL) ...
    double fade_m = kFloorFadeM;  // ... over this far up
    double ground_floor_m = NAN;  // the ground under the aircraft + the clearance
    Rule rule = ground;
    std::string icao;             // the station the rule is from ("" for ground)
};
constexpr size_t kTableBytes = kFogFloorOffset + 16;
// patch_dxil.py HAZE_IDW_KM: b = weight / (d^2 + this^2). At 15 km a station's
// own visibility (LIMS 7 km, its neighbours 60-70 km away) was ~18 % diluted
// at the station itself (8 km, capture 235); at 10 km ~10 %.
constexpr double kHazeIdwKm = 10.0;
constexpr double kHazeHourStep = 0.25;       // a station's haze follows the time of day in steps of this (h)
// "10 km or more" (9999, CAVOK, 10SM) leaves the amount to haze_mapping.h's
// estimate from the air mass and humidity, which in the humid tropics is
// ~60 km. Next to a station whose haze is thicker than 10 km's, such a report
// is taken as just over 10 km (kOpenVisKm), fading back to the estimate with
// distance: by exp(-(d / kOpenPullKm)^2) times that station's weight. SBMN
// 9999 13 km from SBEG 9000 had put Manaus between them at ~17 km; a webcam
// there showed ~10 km (2026-10-29). Never hazier than the report allows.
constexpr double kOpenMinVisKm = 10.0;
constexpr double kOpenVisKm = 12.0;
constexpr double kOpenPullKm = 50.0;

// The haze tunables the weather drives, T1, T2, T3, T4, T5, T6, T9, T10 (weather_feed.cpp kDriven).
using Haze = std::array<float, 8>;

inline Haze haze_values(const haze::Tunables &t)
{
    return { t.bl_top_km, t.bl_edge_km, t.bl_haze, t.ft_haze, t.ft_scale_km, t.brown, t.g, t.angstrom };
}

// The haze strength (T16): the amounts of haze, T3, T4 and T6; its height and colour stay.
inline Haze scaled_haze(Haze h, float strength)
{
    h[2] *= strength;
    h[3] *= strength;
    h[5] *= strength;
    return h;
}

// tunables.ini's values of the Haze tunables and T13: the table's haze rows are
// blended into them by mix, as the add-on blends its own (weather_feed.cpp apply),
// the weather's share scaled by the haze strength.
struct HazeBlend
{
    Haze ini = {};
    float mix = 0.0f;
    float strength = 1.0f;
};
constexpr double kFadeInS = 180.0;       // a new station
constexpr double kFadeOutS = 180.0;      // a station left far behind
constexpr double kRoomFadeS = 60.0;      // a station making room for a nearer one
constexpr double kRoomHoldS = 120.0;     // ... after which only a nearer station gets the slot for this long (the survey comes round every 105 s)
constexpr double kCrossfadeS = 300.0;    // a station's new METAR
constexpr double kPositionWaitS = 10.0;  // for a station's facility data (position, elevation)
constexpr double kDropKm = 200.0;        // stations farther from the aircraft fade out ...
constexpr double kReturnKm = 160.0;      // ... and back in when it comes back within this
constexpr double kInstantS = 30.0;       // after a start or a jump (place or time), stations and their METARs apply
                                         // at once for this long, from the first one in use

// Great-circle distance, degrees in.
inline double distance_km(double lat1, double lon1, double lat2, double lon2)
{
    const double d = 3.14159265358979323846 / 180.0;
    const double a = std::sin((lat2 - lat1) * d * 0.5), b = std::sin((lon2 - lon1) * d * 0.5);
    const double h = a * a + std::cos(lat1 * d) * std::cos(lat2 * d) * b * b;
    return 2.0 * 6371.0 * std::asin(std::min(1.0, std::sqrt(h)));
}

// Where a station's report puts the bottom of its clouds (m above the
// station; NAN: the report doesn't say): its lowest layer's base, FEW to OVC
// (bases an automatic station couldn't measure, FEW///CB, only without a
// measured one), the vertical visibility of an obscured sky, or 5,000 ft with
// no cloud reported below that (CAVOK, NSC, NCD, SKC, CLR).
inline double fog_floor_agl_m(const haze::Metar &m)
{
    if (!m.valid)
        return NAN;
    if (m.obscured)
        return std::isfinite(m.vertical_vis_ft) ? m.vertical_vis_ft * kFt : NAN;
    if (!m.clouds_reported)
        return NAN;
    double measured = NAN, estimated = NAN;
    for (const haze::CloudLayer &l : m.layers)
    {
        if (l.cover < 3 || l.cover > 6)
            continue;
        double &lowest = l.base_estimated ? estimated : measured;
        lowest = std::isfinite(lowest) ? std::min(lowest, l.base_ft) : l.base_ft;
    }
    if (std::isfinite(measured))
        return measured * kFt;
    if (std::isfinite(estimated))
        return estimated * kFt;
    return kNscFt * kFt;  // (no layer: CAVOK, NSC, NCD, SKC, CLR)
}

class StationSet
{
public:
    using Log = std::function<void(const std::string &)>;
    explicit StationSet(Log log) : log_(std::move(log)) {}

    // Forget every station; the next ones appear at once (a new connection, a
    // jump). Their positions are kept: airports don't move.
    void restart()
    {
        for (Station &s : slots_)
            s = Station();
        room_until_ = -1.0;
        instant_pending_ = true;
        instant_until_ = -1.0;
    }

    // A METAR for its station, asked for at (request_lat, request_lon).
    // at_aircraft: asked for where the aircraft is (its nearest station): if
    // the station's position doesn't arrive, the request's stands in, with
    // ground_m (the terrain under the aircraft) for its elevation; a station
    // surveyed elsewhere is used only once its position is known. Returns true
    // for a new station whose position isn't known yet: ask for its facility
    // data (on_position). A new station may have to wait for a slot (allocate),
    // and one known to be out of range stays out: false, as for a known one.
    bool on_metar(const haze::Metar &m, double request_lat, double request_lon, bool at_aircraft, double ground_m,
                  double local_hour, double aircraft_lat, double aircraft_lon, double now)
    {
        Station *s = find(m.icao);
        const bool fresh = s == nullptr;
        const auto known = positions_.find(m.icao);
        const bool position_known = known != positions_.end();
        if (fresh)
        {
            // Judged by where the station is, once that's known: the nearest
            // station to a survey point can be far from the point.
            const double lat = position_known ? known->second.lat : request_lat;
            const double lon = position_known ? known->second.lon : request_lon;
            if (position_known && distance_km(aircraft_lat, aircraft_lon, lat, lon) > kDropKm)
                return false;
            s = allocate(aircraft_lat, aircraft_lon, lat, lon, m.icao, now);
            if (s == nullptr)
                return false;
            *s = Station();
            s->used = true;
            s->icao = m.icao;
            s->added = now;
            s->request_lat = request_lat;  // kept: the aircraft moves on, the station doesn't
            s->request_lon = request_lon;
            s->ground_m = ground_m;
            if (position_known)
            {
                s->lat = lat;
                s->lon = lon;
                s->elevation_m = known->second.elevation_m;
            }
        }
        s->metar = m;
        s->at_aircraft |= at_aircraft;
        s->local_hour = local_hour;
        rebuild(*s, now, fresh ? (at_aircraft ? "new, nearest the aircraft" : "new, surveyed") : nullptr);
        return fresh && !position_known;
    }

    // A station's facility data: its position and elevation.
    void on_position(const std::string &icao, double lat, double lon, double elevation_m, double now)
    {
        if (!std::isfinite(lat) || !std::isfinite(lon))
            return;
        positions_[icao] = { lat, lon, elevation_m };
        Station *s = find(icao);
        if (s == nullptr)
            return;
        s->lat = lat;
        s->lon = lon;
        s->elevation_m = elevation_m;
        rebuild(*s, now, nullptr);
    }

    // Makes stations count once their position is known, fades out those left
    // far behind (and back in on return) and those whose report is stale
    // (haze::kStaleReportMin older than newest_report, the newest report_time the
    // sim has given; -1 none), frees the faded ones. local_hour (the
    // aircraft's): stations' haze follows the time of day between METARs.
    void tick(double aircraft_lat, double aircraft_lon, double now, double local_hour = NAN,
              int64_t newest_report = -1)
    {
        for (size_t i = 0; i < kStations; ++i)
        {
            Station &s = slots_[i];
            if (!s.used)
                continue;
            if (s.ready < 0.0)
            {
                const double position_km = s.known() ? distance_km(aircraft_lat, aircraft_lon, s.lat, s.lon) : NAN;
                if (position_km > kDropKm)  // (on_metar keeps it out from now on)
                {
                    note(s, i, "too far (" + std::to_string(std::lround(position_km)) + " km): not used");
                    s = Station();
                }
                else if (s.known() || (s.at_aircraft && now - s.added >= kPositionWaitS))
                    make_ready(s, i, now);
                else if (now - s.added >= kPositionWaitS)
                {
                    note(s, i, "no position (not an airport?): not used");
                    s = Station();
                }
                continue;
            }
            const int64_t age = newest_report >= 0 && s.metar.report_time >= 0 ? newest_report - s.metar.report_time
                                                                                : 0;
            if (age > haze::kStaleReportMin && !s.leaving)
            {
                s.leaving = true;
                fade(s, 0.0, kRoomFadeS, now);
                note(s, i, "its report is " + std::to_string(age / 60) + " h older than the newest: fading out");
            }
            if (std::isfinite(local_hour) && std::abs(std::remainder(local_hour - s.haze_hour, 24.0)) >= kHazeHourStep)
            {
                s.local_hour = local_hour;
                update_haze(s, now);
            }
            const double km = distance_km(aircraft_lat, aircraft_lon, s.pos_lat(), s.pos_lon());
            if (s.fade_to > 0.0 && km > kDropKm)
            {
                fade(s, 0.0, kFadeOutS, now);
                note(s, i, "left behind (" + std::to_string(std::lround(km)) + " km): fading out");
            }
            else if (s.fade_to <= 0.0 && km < kReturnKm && !s.leaving)
            {
                fade(s, 1.0, kFadeInS, now);
                note(s, i, "back within " + std::to_string(std::lround(km)) + " km: fading in");
            }
            if (s.fade_to <= 0.0 && weight(s, now) <= 0.0)
            {
                note(s, i, "faded out");
                s = Station();
            }
        }
    }

    // The table at `now` (kTableBytes; layout: patch_dxil.py ANCHOR_TABLE),
    // with the haze rows when given a blend (else none: the haze is the add-on's
    // values everywhere) and the cloud density's floor when given (density_floor_at).
    void table(double now, uint8_t *out, const HazeBlend *blend = nullptr, const DensityFloor *floor = nullptr) const
    {
        std::memset(out, 0, kTableBytes);
        const uint32_t header[4] = { kTableMagic, static_cast<uint32_t>(in_use()), static_cast<uint32_t>(kStations),
                                     blend != nullptr ? kHazeMagic : 0 };
        std::memcpy(out, header, sizeof(header));
        const double d = 3.14159265358979323846 / 180.0;
        for (size_t i = 0; i < kStations; ++i)
        {
            const Station &s = slots_[i];
            if (!s.used)
                continue;
            const double lat = s.pos_lat() * d, lon = s.pos_lon() * d;
            const float station[4] = { static_cast<float>(std::cos(lat) * std::cos(lon)),
                                       static_cast<float>(std::cos(lat) * std::sin(lon)),
                                       static_cast<float>(std::sin(lat)), static_cast<float>(weight(s, now)) };
            std::memcpy(out + 16 + 16 * i, station, sizeof(station));
            const Rows rows = current(s, now);
            std::memcpy(out + 16 + 16 * kStations + 16 * kSlices * i, rows.data(), sizeof(rows));
            if (blend == nullptr)
                continue;
            const Haze h = scaled_haze(effective_haze(s, now), blend->strength);
            const auto mixed = [&](size_t k) { return blend->ini[k] + (h[k] - blend->ini[k]) * blend->mix; };
            const float haze_rows[8] = { mixed(0), mixed(2), mixed(3), mixed(4), mixed(5), mixed(7),
                                         static_cast<float>(counts_share(s, now)), 0.0f };
            std::memcpy(out + kHazeOffset + kHazeRowBytes * i, haze_rows, sizeof(haze_rows));
        }
        if (floor != nullptr && std::isfinite(floor->floor_m))
        {
            // (whole metres: the ground moves under a flying aircraft, and every change is an upload)
            const float f[4] = { static_cast<float>(std::round(floor->floor_m)), 0.0f,
                                 static_cast<float>(floor->fade_m),
                                 static_cast<float>(std::round(floor->ground_floor_m)) };
            std::memcpy(out + kFogFloorOffset, f, sizeof(f));
            std::memcpy(out + kFogFloorOffset + 4, &kFogFloorMagic, 4);
        }
    }

    // The in-cloud fog's floor at a point (m MSL; NAN: none): from the nearest
    // station in use within kFogFloorKm whose report places its clouds
    // (fog_floor_agl_m), above its elevation. *icao: that station.
    double fog_floor_at(double lat, double lon, double now, std::string *icao = nullptr) const
    {
        double best_km = kFogFloorKm, floor_m = NAN;
        for (const Station &s : slots_)
        {
            if (!s.used || !(weight(s, now) > 0.0))
                continue;
            const double agl = fog_floor_agl_m(s.metar);
            const double km = distance_km(lat, lon, s.pos_lat(), s.pos_lon());
            if (!std::isfinite(agl) || !(km <= best_km))
                continue;
            best_km = km;
            floor_m = (std::isfinite(s.elevation_m) ? s.elevation_m : s.ground_m) + agl;
            if (icao != nullptr)
                *icao = s.icao;
        }
        return floor_m;
    }

    // The cloud density's floor at the aircraft (lat, lon, the ground under it
    // ground_m MSL), clear_m the clearance above the ground (kGroundClearM):
    // ground + clearance, or the nearest station's reported base where that is
    // higher (fog_floor_at); from the ground up, or from a low deck's base,
    // with a clear report from the aircraft's own station (kOwnStationKm).
    DensityFloor density_floor_at(double lat, double lon, double now, double ground_m,
                                  double clear_m = kGroundClearM) const
    {
        DensityFloor f;
        f.floor_m = f.ground_floor_m = ground_m + clear_m;
        std::string icao;
        const double base = fog_floor_at(lat, lon, now, &icao);
        if (std::isfinite(base) && base > f.floor_m)
        {
            f.floor_m = base;
            f.rule = DensityFloor::reported;
            f.icao = icao;
        }
        const Station *own = nullptr;
        double best_km = kOwnStationKm;
        for (const Station &s : slots_)
        {
            if (!s.used || !(weight(s, now) > 0.0))
                continue;
            const double km = distance_km(lat, lon, s.pos_lat(), s.pos_lon());
            if (!(km <= best_km))
                continue;
            best_km = km;
            own = &s;
        }
        if (own == nullptr || own->leaving || own->metar.depicted || !own->metar.valid)
            return f;
        const double elevation = std::isfinite(own->elevation_m) ? own->elevation_m : own->ground_m;
        if (!(std::abs(elevation - ground_m) <= kOwnStationDzM))
            return f;
        const haze::Metar &m = own->metar;
        if (m.obscured || (m.fog && m.vis_m < kFogVisM))
        {
            f.floor_m = ground_m;
            f.fade_m = std::max(clear_m, kFloorFadeM);
            f.rule = DensityFloor::fog;
            f.icao = own->icao;
            return f;
        }
        double deck_ft = NAN;
        for (const haze::CloudLayer &l : m.layers)
            if (l.cover >= 5 && l.cover <= 6 && !l.base_estimated && !(l.base_ft >= deck_ft))
                deck_ft = l.base_ft;
        if (deck_ft * kFt < clear_m)
        {
            f.floor_m = std::max(elevation, ground_m) + deck_ft * kFt;
            f.rule = DensityFloor::low_deck;
            f.icao = own->icao;
        }
        return f;
    }

    // The stations' haze at a point, weighted as the atmosphere passes weigh
    // them (b = weight / (d^2 + kHazeIdwKm^2)); unblended (the weather's own
    // values). Returns how many stations count, 0 for none (out unchanged).
    size_t haze_at(double lat, double lon, double now, Haze &out) const
    {
        double sum = 0.0;
        std::array<double, std::tuple_size_v<Haze>> acc = {};
        size_t n = 0;
        for (const Station &s : slots_)
        {
            const double w = s.used ? weight(s, now) * counts_share(s, now) : 0.0;
            if (!(w > 0.0))
                continue;
            const double km = distance_km(lat, lon, s.pos_lat(), s.pos_lon());
            const double b = w / (km * km + kHazeIdwKm * kHazeIdwKm);
            const Haze h = effective_haze(s, now);
            for (size_t k = 0; k < acc.size(); ++k)
                acc[k] += b * h[k];
            sum += b;
            ++n;
        }
        if (n == 0 || !(sum > 0.0))
            return 0;
        for (size_t k = 0; k < acc.size(); ++k)
            out[k] = static_cast<float>(acc[k] / sum);
        return n;
    }

    size_t in_use() const
    {
        return static_cast<size_t>(std::count_if(slots_.begin(), slots_.end(), [](const Station &s) { return s.used; }));
    }

private:
    struct Station
    {
        bool used = false;
        std::string icao;
        haze::Metar metar;
        double request_lat = NAN, request_lon = NAN, ground_m = 0.0, local_hour = 12.0;
        bool at_aircraft = false;
        bool leaving = false;  // fading out to make room for a nearer station
        double lat = NAN, lon = NAN, elevation_m = NAN;  // facility data
        double added = 0.0, ready = -1.0;  // ready: when it began to count (-1: waiting for its position)
        Rows from = {}, to = {};           // the crossfade between METARs ...
        double change = -1e9;              // ... from this moment
        Haze haze_from = {}, haze_to = {}; // ... and of the haze, which changes on its own
        double haze_change = -1e9;
        double haze_hour = NAN;            // the local hour haze_to is for
        double open_from = 0.0, open_to = 0.0;     // the report's visibility is open-ended (1), crossfaded with the haze ...
        double counts_from = 0.0, counts_to = 0.0; // ... and it has one (1)
        double kind_change = -1e9;                 // ... from this moment
        double fade_from = 0.0, fade_to = 0.0, fade_start = 0.0, fade_len = 0.0;
        std::string described;

        bool known() const { return std::isfinite(lat) && std::isfinite(lon); }
        double pos_lat() const { return known() ? lat : request_lat; }
        double pos_lon() const { return known() ? lon : request_lon; }
    };

    static double weight(const Station &s, double now)
    {
        if (s.ready < 0.0)
            return 0.0;
        const double t = s.fade_len > 0.0 ? std::clamp((now - s.fade_start) / s.fade_len, 0.0, 1.0) : 1.0;
        return s.fade_from + (s.fade_to - s.fade_from) * t;
    }

    static void fade(Station &s, double to, double seconds, double now)
    {
        s.fade_from = weight(s, now);
        s.fade_to = to;
        s.fade_start = now;
        s.fade_len = seconds;
    }

    // The crossfade, smoothstepped; each value blended by how much each METAR
    // describes the slice, so a slice coming into view keeps its new value.
    static Rows current(const Station &s, double now)
    {
        double t = std::clamp((now - s.change) / kCrossfadeS, 0.0, 1.0);
        t = t * t * (3.0 - 2.0 * t);
        if (t >= 1.0)
            return s.to;
        Rows out;
        for (size_t k = 0; k < kSlices; ++k)
        {
            const Row &a = s.from[k], &b = s.to[k];
            const double wa = a[1] * (1.0 - t), wb = b[1] * t, sum = wa + wb;
            const double fa = sum > 0.0 ? wa / sum : 1.0 - t, fb = 1.0 - fa;
            out[k] = { static_cast<float>(fa * a[0] + fb * b[0]), static_cast<float>(sum),
                       static_cast<float>(fa * a[2] + fb * b[2]), static_cast<float>(fa * a[3] + fb * b[3]) };
        }
        return out;
    }

    // How far a change in the report's kind of visibility has come, smoothstepped like the haze's.
    static double kind_progress(const Station &s, double now)
    {
        const double t = std::clamp((now - s.kind_change) / kCrossfadeS, 0.0, 1.0);
        return t * t * (3.0 - 2.0 * t);
    }

    // A METAR without a visibility gives haze only from humidity: such a
    // station stays out of the haze field (its clouds still count). Crossfaded:
    // going by the latest report alone changed the haze in one frame (issue 19).
    static double counts_share(const Station &s, double now)
    {
        return s.counts_from + (s.counts_to - s.counts_from) * kind_progress(s, now);
    }

    static double open_share(const Station &s, double now)
    {
        return s.open_from + (s.open_to - s.open_from) * kind_progress(s, now);
    }

    // The haze's crossfade, smoothstepped like the rows'.
    static Haze current_haze(const Station &s, double now)
    {
        double t = std::clamp((now - s.haze_change) / kCrossfadeS, 0.0, 1.0);
        t = t * t * (3.0 - 2.0 * t);
        if (t >= 1.0)
            return s.haze_to;
        Haze out;
        for (size_t k = 0; k < out.size(); ++k)
            out[k] = static_cast<float>(s.haze_from[k] + (s.haze_to[k] - s.haze_from[k]) * t);
        return out;
    }

    // The station's haze as the field uses it: current_haze, with an
    // open-ended visibility (kOpenVisKm, above) set by its neighbours.
    Haze effective_haze(const Station &s, double now) const
    {
        Haze h = current_haze(s, now);
        const double open_part = open_share(s, now);
        if (!(open_part > 0.0))
            return h;
        // (haze_mapping.h: the surface aerosol T3 + T4 = sigma / kStockMieExtinction, sigma = 3 / V - Rayleigh)
        const auto sigma_at = [](double km) { return 3.0 / km - haze::kRayleigh550; };
        const double open = sigma_at(kOpenMinVisKm), k = haze::kStockMieExtinction;
        double pull = 0.0;
        for (const Station &o : slots_)
        {
            const double w = &o != &s && o.used ? weight(o, now) * counts_share(o, now) * (1.0 - open_share(o, now)) : 0.0;
            if (!(w > 0.0))
                continue;
            const Haze ho = current_haze(o, now);
            const double thicker = std::clamp(((ho[2] + ho[3]) * k - open) / (0.1 * open), 0.0, 1.0);
            const double km = distance_km(s.pos_lat(), s.pos_lon(), o.pos_lat(), o.pos_lon());
            pull = std::max(pull, w * thicker * std::exp(-(km / kOpenPullKm) * (km / kOpenPullKm)));
        }
        const double plain = (h[2] + h[3]) * k;
        const double own = std::min(plain, open);  // the report: at least 10 km
        const double sigma = own + std::max(sigma_at(kOpenVisKm) - own, 0.0) * pull;
        h[2] = static_cast<float>(std::max((plain + (sigma - plain) * open_part) / k - h[3], 0.0));
        return h;
    }

    // The station's haze from its latest METAR, at its elevation and local
    // hour; a change while it counts crossfades, otherwise it takes effect at once.
    void update_haze(Station &s, double now)
    {
        haze::Inputs in;
        in.metar = s.metar;
        in.ground_km = (std::isfinite(s.elevation_m) ? s.elevation_m : s.ground_m) * 0.001;
        in.local_hour = s.local_hour;
        const Haze h = haze_values(haze::derive(in));
        s.haze_hour = s.local_hour;
        const bool crossfade = crossfades(s, now);
        const double open = s.metar.vis_open ? 1.0 : 0.0, counts = std::isfinite(s.metar.vis_m) ? 1.0 : 0.0;
        if (open != s.open_to || counts != s.counts_to)
        {
            s.open_from = crossfade ? open_share(s, now) : open;
            s.counts_from = crossfade ? counts_share(s, now) : counts;
            s.kind_change = crossfade ? now : -1e9;
            s.open_to = open;
            s.counts_to = counts;
            if (crossfade)
                note(s, static_cast<size_t>(&s - slots_.data()),
                     std::string("visibility now ") + (counts <= 0.0 ? "not reported" : open > 0.0 ? "open-ended" : "a number") +
                         ": the haze crossfades over " + std::to_string(std::lround(kCrossfadeS)) + " s");
        }
        if (h == s.haze_to)
            return;
        s.haze_from = crossfade ? current_haze(s, now) : h;
        s.haze_change = crossfade ? now : -1e9;
        s.haze_to = h;
    }

    Station *find(const std::string &icao)
    {
        for (Station &s : slots_)
            if (s.used && s.icao == icao)
                return &s;
        return nullptr;
    }

    // A free slot. With all in use, a station nearer the aircraft than the
    // farthest one in use makes that one fade out (kRoomFadeS); the new station
    // gets the slot with a later METAR (the survey comes round within two
    // minutes). A station in use is never dropped at once: that changed the
    // clouds abruptly. For kRoomHoldS the freed slot goes only to a station
    // nearer than the one that left: given to the next METAR, it went back to
    // that one, which then made room again, for ever. Every swap now brings the
    // set closer to the aircraft, so it settles.
    Station *allocate(double aircraft_lat, double aircraft_lon, double lat, double lon, const std::string &for_icao,
                      double now)
    {
        const double km = distance_km(aircraft_lat, aircraft_lon, lat, lon);
        Station *free_slot = nullptr;
        size_t free_slots = 0;
        for (Station &s : slots_)
            if (!s.used)
            {
                free_slot = free_slot != nullptr ? free_slot : &s;
                ++free_slots;
            }
        if (free_slot != nullptr)
        {
            const bool open = now >= room_until_ || free_slots > 1 ||
                              km < distance_km(aircraft_lat, aircraft_lon, room_lat_, room_lon_);
            return open ? free_slot : nullptr;
        }
        size_t farthest = kStations;
        double farthest_km = -1.0;
        for (size_t i = 0; i < kStations; ++i)
        {
            if (slots_[i].leaving)
                return nullptr;  // one is making room already
            const double slot_km = distance_km(aircraft_lat, aircraft_lon, slots_[i].pos_lat(), slots_[i].pos_lon());
            if (slot_km > farthest_km)
            {
                farthest = i;
                farthest_km = slot_km;
            }
        }
        if (farthest == kStations || !(km < farthest_km))  // (NAN: the aircraft's position unknown)
            return nullptr;
        Station &f = slots_[farthest];
        const std::string why = " for " + for_icao + " (" + std::to_string(std::lround(farthest_km)) + " km away, " +
                                for_icao + " " + std::to_string(std::lround(km)) + " km; all " +
                                std::to_string(kStations) + " slots in use)";
        if (f.ready < 0.0)  // not counting yet: nothing to fade
        {
            note(f, farthest, "dropped" + why);
            return &f;
        }
        f.leaving = true;
        fade(f, 0.0, kRoomFadeS, now);
        note(f, farthest, "making room" + why + ": fading out over " + std::to_string(std::lround(kRoomFadeS)) + " s");
        room_lat_ = f.pos_lat();
        room_lon_ = f.pos_lon();
        room_until_ = now + kRoomFadeS + kRoomHoldS;
        return nullptr;
    }

    void make_ready(Station &s, size_t i, double now)
    {
        s.ready = now;
        if (instant_pending_)
        {
            instant_pending_ = false;
            instant_until_ = now + kInstantS;
        }
        const bool instant = now <= instant_until_;
        s.fade_from = instant ? 1.0 : 0.0;
        s.fade_to = 1.0;
        s.fade_start = now;
        s.fade_len = instant ? 0.0 : kFadeInS;
        s.from = s.to;
        s.change = -1e9;
        s.haze_from = s.haze_to;
        s.haze_change = -1e9;
        note(s, i, instant ? "in use at once (start of the flight or after a jump)"
                           : "in use, fading in over " + std::to_string(std::lround(kFadeInS)) + " s");
    }

    // A change to a station in use crossfades; one that doesn't count yet, or
    // one within kInstantS after a start or a jump (the weather of another
    // place or time: wanted at once, not over minutes), takes effect at once.
    bool crossfades(const Station &s, double now) const
    {
        return weight(s, now) > 0.0 && now > instant_until_;
    }

    // The station's rows from its latest METAR and position; a change while it
    // counts crossfades (crossfades()), otherwise it takes effect at once.
    void rebuild(Station &s, double now, const char *why)
    {
        const double elevation = std::isfinite(s.elevation_m) ? s.elevation_m : s.ground_m;
        const Anchor a = from_metar(s.metar, s.pos_lat(), s.pos_lon(), elevation, s.local_hour);
        const Rows rows = a.rows();
        bool crossfade = false;
        if (rows != s.to)
        {
            crossfade = crossfades(s, now);
            s.from = crossfade ? current(s, now) : rows;
            s.change = crossfade ? now : -1e9;
            s.to = rows;
        }
        update_haze(s, now);
        std::string line = a.valid ? a.describe() : "cloud anchor " + s.icao + ": no sky condition in the METAR";
        if (!s.known())
            line += s.at_aircraft ? " (station position unknown: the aircraft's at the request)"
                                  : " (station position unknown)";
        if (line == s.described && why == nullptr)
            return;
        s.described = line;
        const size_t i = static_cast<size_t>(&s - slots_.data());
        std::string tail = why ? why : (crossfade ? "crossfading over " + std::to_string(std::lround(kCrossfadeS)) + " s"
                                                  : "updated");
        log_(line + " [station " + std::to_string(i) + ": " + tail + "]");
    }

    void note(const Station &s, size_t i, const std::string &what)
    {
        log_("cloud anchor " + s.icao + " [station " + std::to_string(i) + "]: " + what);
    }

    struct Position
    {
        double lat, lon, elevation_m;
    };

    Log log_;
    std::array<Station, kStations> slots_ = {};
    std::unordered_map<std::string, Position> positions_;  // facility data, kept after a station leaves its slot
    double room_lat_ = NAN, room_lon_ = NAN;               // where the station that last made room was ...
    double room_until_ = -1.0;                             // ... and until when a free slot only goes to one nearer
    bool instant_pending_ = true;
    double instant_until_ = -1.0;
};
} // namespace anchor
