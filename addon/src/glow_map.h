// The airport glow map (ground lighting; notes/ground-lighting.md): the sim's light points (the vertex shaders'
// records, LIGHT_POINT_REGION) -> the light they put into fog, on a lattice around the camera. No fog in it: built
// once per set of lights. tools/glow_map_lab.py is the same in numpy; tools/test_glow_map.py holds them together.
#pragma once

#include <set>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <map>
#include <thread>
#include <vector>

namespace glow_map
{
constexpr int kN = 256;                 // cells a side
constexpr float kCellM = 15.625f;       // (4 km a side)
constexpr int kSlices = 7;
// A slice's height above the lights' plane: kHeight0 (kHeightBase^k - 1): 0, 2.6, 8.6, 22, 54, 127, 294 m (the
// shader: k = log(1 + h / kHeight0) / log(kHeightBase))
constexpr float kHeight0 = 2.0f, kHeightBase = 2.3f;
inline float slice_height(int k) { return kHeight0 * (std::pow(kHeightBase, float(k)) - 1.0f); }
constexpr float kSoftM = 6.0f;          // the kernel's softening: nearer, a lamp's own halo carries its light
constexpr float kLengthM = 300.0f;      // light lost on its way through fog
constexpr float kReachM = 900.0f;       // no light of a lamp beyond (fading over the last quarter)
constexpr float kBack = 0.1f;           // a one-way light's share behind it
constexpr float kGamma = 2.2f;          // the record's colour bytes -> linear (open: to settle in the sim)
constexpr float kLightsReachM = 3000.0f;  // lights farther from the camera are left out

// The record's words (tools/patch_dxil.py, patch_light_points).
constexpr int kRecordWords = 32;
constexpr int kWordCount = 1, kWordFrame = 3, kWordKind = 4, kWordRaw = 5, kWordTurn = 20, kWordPlace = 29;
constexpr uint32_t kKindAirport = 48, kKindMacroBit = 1u << 16, kKindTurnBit = 1u << 17;
// The lamps: vh_macro_lights' records (patch_dxil.py LIGHT_LAMP_STRIDE): floodlights, street lamps, obstruction lights
constexpr uint32_t kKindLamp = 44;
// A lamp's intensity in the airport list's measure. A guess to settle in the sim: the lamps' reads like candela (a
// floodlight 47000-63000, a street lamp 314), the list's runway edge light is 312 (in reality about 10000 cd).
constexpr float kLampScale = 0.03f;
constexpr float kLampConeMin = 0.05f;  // a cone narrower than this cosine: a one-way light; wider: all around
// A lamp's softening (17 Dec: with the list's 6 m a floodlight was a peak a cell wide, which the view's few points
// hit or missed: its glow changed as the camera moved, and stood as a column over the mast)
constexpr float kLampSoftM = 25.0f;

struct Light
{
    float place[3];  // camera-relative at the read, world axes, y up, metres
    float way[3];    // unit; 0 0 0: shines all around
    float power[3];  // linear colour x intensity (the sim's) x the share of the time it is on
    uint32_t key[4];  // the record's position (its bits) and its turn's first value: what the vertex shader sees of it
};

struct Map
{
    float plane[3] = {};   // the lights' plane: y = plane[0] + plane[1] x + plane[2] z
    float origin[2] = {};  // x, z of cell (0, 0)'s low corner
    std::vector<float> rgb;  // [slice][x][z][3]
};

inline float half_to_float(uint16_t h)
{
    const uint32_t sign = uint32_t(h & 0x8000u) << 16, exp = (h >> 10) & 0x1Fu, man = h & 0x3FFu;
    uint32_t bits;
    if (exp == 0)
    {
        if (man == 0)
            bits = sign;
        else
        {
            int e = -1;
            uint32_t m = man;
            do { ++e; m <<= 1; } while (!(m & 0x400u));
            bits = sign | uint32_t(127 - 15 - e) << 23 | (m & 0x3FFu) << 13;
        }
    }
    else if (exp == 31)
        bits = sign | 0x7F800000u | man << 13;
    else
        bits = sign | (exp + 127 - 15) << 23 | man << 13;
    float f;
    std::memcpy(&f, &bits, 4);
    return f;
}

// The airport list's lights among `count` records: each light once, within kLightsReachM. The records must be of one
// pass over the list. frame0 < 0 (a capture's file, armed for several frames): the frame with the most records.
// Else (the add-on's read, which arms one rendered frame: glow's advance_ground_glow) the records of the `frames`
// frame numbers from frame0 (16 bits) whose running count is over `after` (the read before's last).
// lamps: the lamps' share (kKindLamp records; 0: without them). A lamp's key is 0: never the anchor.
inline bool is_airport_kind(uint32_t kind) { return (kind & 0xFFu) == kKindAirport && !(kind & kKindMacroBit); }
inline bool is_lamp_kind(uint32_t kind) { return (kind & 0xFFu) == kKindLamp && (kind & kKindMacroBit); }
// The airport list's lights' classes, each with its own level (patch_dxil.py LIGHT_LEVEL's comment; the vertex
// shader's test is this one): the strong lights (runway edge, threshold and end) and the white ones of any strength
// (a smaller runway's edge lights), the others (taxiway centre lines and edge lights, coloured), and the strong ones
// with a cut-off plane (the PAPIs).
constexpr int kClassRunway = 0, kClassTaxiway = 1, kClassPapi = 2, kClasses = 3;
constexpr float kStrong = 100.0f;
constexpr uint32_t kKindCut = 0xBu, kWhiteRg = 200, kWhiteB = 128;
inline int light_class(uint32_t flags, float intensity)
{
    if (intensity >= kStrong)
        return (flags >> 28) == kKindCut ? kClassPapi : kClassRunway;
    const bool white = (flags & 0xFFu) >= kWhiteRg && ((flags >> 8) & 0xFFu) >= kWhiteRg && ((flags >> 16) & 0xFFu) >= kWhiteB;
    return white ? kClassRunway : kClassTaxiway;
}

// levels: the airport lights' power times their class's (nullptr: 1).
inline std::vector<Light> lights_from_records(const uint32_t *records, size_t count, int frame0 = -1, int frames = 0,
                                              uint32_t after = 0, float lamps = 1.0f, const float *levels = nullptr)
{
    std::vector<const uint32_t *> rows, lamp_rows;
    std::map<uint32_t, size_t> per_frame;
    for (size_t i = 0; i < count; ++i)
    {
        const uint32_t *r = records + i * kRecordWords;
        const bool lamp = lamps > 0.0f && is_lamp_kind(r[kWordKind]);
        if ((!is_airport_kind(r[kWordKind]) && !lamp) || !(r[kWordKind] & kKindTurnBit))
            continue;
        if (frame0 >= 0 && (((r[kWordFrame] - uint32_t(frame0)) & 0xFFFFu) >= uint32_t(frames) || r[kWordCount] <= after))
            continue;
        (lamp ? lamp_rows : rows).push_back(r);
        ++per_frame[r[kWordFrame]];
    }
    std::vector<Light> lights;
    if (rows.empty() && lamp_rows.empty())
        return lights;
    if (frame0 < 0)
    {
        uint32_t fullest = 0;
        size_t most = 0;
        for (const auto &[f, n] : per_frame)
            if (n > most)  // (of equals the first, as tools/glow_map_lab.py)
                fullest = f, most = n;
        for (auto *set : {&rows, &lamp_rows})
            set->erase(std::remove_if(set->begin(), set->end(), [=](const uint32_t *r) { return r[kWordFrame] != fullest; }),
                       set->end());
    }
    const auto less = [](const uint32_t *a, const uint32_t *b) {
        return std::memcmp(a + kWordRaw, b + kWordRaw, 4 * (kRecordWords - kWordRaw)) < 0;
    };
    std::sort(rows.begin(), rows.end(), less);
    rows.erase(std::unique(rows.begin(), rows.end(),
                           [&](const uint32_t *a, const uint32_t *b) { return !less(a, b) && !less(b, a); }),
               rows.end());
    for (const uint32_t *r : rows)
    {
        Light l{};
        float turn[9], intensity, timing[3];
        std::memcpy(l.place, r + kWordPlace, 12);
        std::memcpy(l.key, r + kWordRaw, 12);
        l.key[3] = 0;  // (not the turn: its last bits change as the camera moves)
        std::memcpy(turn, r + kWordTurn, 36);
        std::memcpy(&intensity, r + kWordRaw + 4, 4);
        std::memcpy(timing, r + kWordRaw + 5, 12);
        if (!(std::hypot(l.place[0], l.place[2]) < kLightsReachM) || !std::isfinite(l.place[1]) || !(intensity > 0.0f))
            continue;
        const uint32_t flags = r[kWordRaw + 3];
        const bool flashing = timing[0] != 0.0f || timing[1] != 0.0f || timing[2] != 0.0f;
        const float level = levels != nullptr ? levels[light_class(flags, intensity)] : 1.0f;
        for (int c = 0; c < 3; ++c)
            l.power[c] = std::pow(float((flags >> (8 * c)) & 0xFFu) / 255.0f, kGamma) * intensity * level *
                         (flashing ? 0.5f : 1.0f);
        const float dx = half_to_float(uint16_t(r[kWordRaw + 8])), dz = half_to_float(uint16_t(r[kWordRaw + 9]));
        const float flat = std::hypot(dx, dz);
        if ((flags >> 28) != 1u && flat > 0.5f)  // (1: all around)
        {
            const float d[3] = {dx / flat, 0.2f, dz / flat};
            float len = 0.0f;
            for (int k = 0; k < 3; ++k)
            {
                l.way[k] = turn[3 * k] * d[0] + turn[3 * k + 1] * d[1] + turn[3 * k + 2] * d[2];
                len += l.way[k] * l.way[k];
            }
            len = std::sqrt(len);
            for (float &w : l.way)
                w = len > 0.0f ? w / len : 0.0f;
        }
        lights.push_back(l);
    }
    // The lamps: each once (the sim draws a lamp as a light volume and, far away, as a sprite too: the same record at
    // the same place, to an eighth of a metre)
    std::vector<std::pair<std::array<uint32_t, 14>, const uint32_t *>> lamps_seen;
    for (const uint32_t *r : lamp_rows)
    {
        float p[3];
        std::memcpy(p, r + kWordPlace, 12);
        if (!std::isfinite(p[0]) || !std::isfinite(p[1]) || !std::isfinite(p[2]) || !(std::hypot(p[0], p[2]) < kLightsReachM))
            continue;
        std::array<uint32_t, 14> k;
        std::memcpy(k.data(), r + kWordRaw, 44);
        for (int c = 0; c < 3; ++c)
            k[size_t(11 + c)] = uint32_t(int32_t(std::floor(p[c] * 8.0f + 0.5f)));
        lamps_seen.emplace_back(k, r);
    }
    std::sort(lamps_seen.begin(), lamps_seen.end(), [](const auto &a, const auto &b) { return a.first < b.first; });
    lamps_seen.erase(std::unique(lamps_seen.begin(), lamps_seen.end(),
                                 [](const auto &a, const auto &b) { return a.first == b.first; }),
                     lamps_seen.end());
    for (const auto &seen : lamps_seen)
    {
        const uint32_t *r = seen.second;
        Light l{};
        std::memcpy(l.place, r + kWordPlace, 12);
        const uint32_t colour = r[kWordRaw + 7], w8 = r[kWordRaw + 8];
        const float intensity = half_to_float(uint16_t(w8)) * 64.0f, cone = half_to_float(uint16_t(w8 >> 16));
        const bool flashing = half_to_float(uint16_t(r[kWordRaw + 9])) > 0.0f;
        const bool turning = half_to_float(uint16_t(r[kWordRaw + 4] >> 16)) > 0.0f;
        const bool one_way = cone > kLampConeMin;
        if (!(intensity > 0.0f) || !std::isfinite(intensity))
            continue;
        const float share = lamps * kLampScale * (flashing ? 0.5f : 1.0f) * (turning && one_way ? 0.25f : 1.0f);
        for (int c = 0; c < 3; ++c)
            l.power[c] = float((colour >> (8 * c)) & 0xFFu) / 255.0f * intensity * share;
        if (one_way && !turning)
        {
            float turn[9];
            std::memcpy(turn, r + kWordTurn, 36);
            const float d[3] = {half_to_float(uint16_t(r[kWordRaw + 3])), half_to_float(uint16_t(r[kWordRaw + 3] >> 16)),
                                half_to_float(uint16_t(r[kWordRaw + 4]))};
            float len = 0.0f;
            for (int k = 0; k < 3; ++k)
            {
                l.way[k] = turn[3 * k] * d[0] + turn[3 * k + 1] * d[1] + turn[3 * k + 2] * d[2];
                len += l.way[k] * l.way[k];
            }
            len = std::sqrt(len);
            for (float &w : l.way)
                w = len > 0.0f && std::isfinite(len) ? w / len : 0.0f;
        }
        lights.push_back(l);
    }
    return lights;
}
inline bool has_key(const Light &l) { return (l.key[0] | l.key[1] | l.key[2] | l.key[3]) != 0; }

inline float kernel(float r, float soft = kSoftM)
{
    const float edge = std::clamp((kReachM - r) / (0.25f * kReachM), 0.0f, 1.0f);
    return std::exp(-r / kLengthM) / (r * r + soft * soft) * edge;
}

// The lamps seen so far (17 Dec: the sim draws only the lamps in or near the view: 106 to 2517 of them from one
// place, and the map lost the others). Their places relative to a reference light (the map's anchor), so reads from
// different camera places add up. A lamp is one of an earlier read's when its power and direction are and it stands
// within half a metre (the sim's axes turn with the camera's place on the globe: decimetres over kilometres); the
// lamps of one read are all different (a mast's heads stand closer than that).
struct LampMemory
{
    std::vector<Light> lamps;  // (in the order they were first seen: a new one goes to the end)
    uint32_t epoch = 0;        // goes up when lamps leave: until then the first n lamps stay the same n
    void clear()
    {
        lamps.clear();
        ++epoch;
    }
    void shift(const float *d)  // (to another reference: d = the old one's place less the new one's)
    {
        for (Light &l : lamps)
            for (int c = 0; c < 3; ++c)
                l.place[c] += d[c];
    }
    // The read's lamps (camera-relative; ref: the reference's place at that read) added; those within kLightsReachM
    // of the camera returned, camera-relative, the others forgotten.
    std::vector<Light> merge(const std::vector<Light> &read, const float *ref)
    {
        using Cell = std::array<int32_t, 6>;
        const auto cell_of = [](const Light &l, int dx, int dy, int dz) {
            Cell c;
            std::memcpy(c.data(), l.power, 12);
            c[3] = int32_t(std::floor(l.place[0])) + dx;
            c[4] = int32_t(std::floor(l.place[1])) + dy;
            c[5] = int32_t(std::floor(l.place[2])) + dz;
            return c;
        };
        const size_t before = lamps.size();
        lamps.erase(std::remove_if(lamps.begin(), lamps.end(), [&](const Light &l) {
                        return !(std::hypot(l.place[0] + ref[0], l.place[2] + ref[2]) < kLightsReachM);
                    }), lamps.end());
        if (lamps.size() != before)
            ++epoch;
        std::map<Cell, std::vector<size_t>> cells;
        for (size_t i = 0; i < lamps.size(); ++i)
            cells[cell_of(lamps[i], 0, 0, 0)].push_back(i);
        for (const Light &r : read)
        {
            Light l = r;
            for (int c = 0; c < 3; ++c)
                l.place[c] -= ref[c];
            bool known = false;
            for (int n = 0; n < 27 && !known; ++n)
            {
                const auto it = cells.find(cell_of(l, n % 3 - 1, n / 3 % 3 - 1, n / 9 - 1));
                if (it == cells.end())
                    continue;
                for (size_t i : it->second)
                {
                    bool same = true;
                    for (int c = 0; c < 3; ++c)
                        same = same && std::abs(lamps[i].place[c] - l.place[c]) < 0.5f && std::abs(lamps[i].way[c] - l.way[c]) < 0.05f;
                    known = known || same;
                }
            }
            if (!known)
                lamps.push_back(l);  // (not into cells: the read's own lamps aren't compared with each other)
        }
        std::vector<Light> out = lamps;
        for (Light &l : out)
            for (int c = 0; c < 3; ++c)
                l.place[c] += ref[c];
        return out;
    }
};

// An empty map around (cx, cz) with the lights' plane.
inline void prepare(const std::vector<Light> &lights, float cx, float cz, Map &map)
{
    // The plane by least squares (normal equations; level through the mean when the lights don't span one). Of the
    // airport list's lights (on the ground) when there are any: lamps stand on masts and roofs.
    double s[3][3] = {}, t[3] = {};
    const bool keyed = std::any_of(lights.begin(), lights.end(), has_key);
    for (const Light &l : lights)
    {
        if (keyed && !has_key(l))
            continue;
        const double m[3] = {1.0, l.place[0], l.place[2]};
        for (int i = 0; i < 3; ++i)
        {
            t[i] += m[i] * l.place[1];
            for (int j = 0; j < 3; ++j)
                s[i][j] += m[i] * m[j];
        }
    }
    const double det = s[0][0] * (s[1][1] * s[2][2] - s[1][2] * s[2][1]) - s[0][1] * (s[1][0] * s[2][2] - s[1][2] * s[2][0]) +
                       s[0][2] * (s[1][0] * s[2][1] - s[1][1] * s[2][0]);
    map.plane[0] = s[0][0] > 0.0 ? float(t[0] / s[0][0]) : 0.0f;
    map.plane[1] = map.plane[2] = 0.0f;
    if (std::abs(det) > 1e-3 * s[0][0] * s[1][1] * s[2][2] && s[0][0] > 3.5)
    {
        double sol[3];
        for (int k = 0; k < 3; ++k)
        {
            double a[3][3];
            for (int i = 0; i < 3; ++i)
                for (int j = 0; j < 3; ++j)
                    a[i][j] = j == k ? t[i] : s[i][j];
            sol[k] = (a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1]) - a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0]) +
                      a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0])) / det;
        }
        for (int k = 0; k < 3; ++k)
            map.plane[k] = float(sol[k]);
    }
    map.origin[0] = cx - 0.5f * kN * kCellM;
    map.origin[1] = cz - 0.5f * kN * kCellM;
    map.rgb.assign(size_t(kSlices) * kN * kN * 3, 0.0f);
}

// The lights' kernels added to a prepared map: every light's into the cells in its reach. A map with lights in it
// takes more (lamps the sim showed later: the same sums as a map built of all of them at once, but for their order).
// threads: the map's rows shared out among that many; each cell's sum is the same whatever their number.
inline void splat(const std::vector<Light> &lights, Map &map, int threads = 1)
{
    // The kernel by distance, a table (linear between entries of kTableStepM).
    constexpr float kTableStepM = 0.25f;
    static std::vector<float> list_table, lamp_table;
    if (list_table.empty())
    {
        list_table.resize(size_t(kReachM / kTableStepM) + 2);
        lamp_table.resize(list_table.size());
        for (size_t i = 0; i < list_table.size(); ++i)
        {
            list_table[i] = kernel(float(i) * kTableStepM);
            lamp_table[i] = kernel(float(i) * kTableStepM, kLampSoftM);
        }
    }
    float heights[kSlices];
    for (int k = 0; k < kSlices; ++k)
        heights[k] = slice_height(k);
    const int reach = int(std::ceil(kReachM / kCellM));
    const auto rows = [&](int x_first, int x_end) {
    for (const Light &l : lights)
    {
        const bool one_way = l.way[0] != 0.0f || l.way[1] != 0.0f || l.way[2] != 0.0f;
        const std::vector<float> &table = has_key(l) ? list_table : lamp_table;
        const int ix = int(std::floor((l.place[0] - map.origin[0]) / kCellM)), iz = int(std::floor((l.place[2] - map.origin[1]) / kCellM));
        for (int x = std::max(x_first, ix - reach); x <= std::min(x_end - 1, ix + reach + 1); ++x)
        {
            const float px = map.origin[0] + (float(x) + 0.5f) * kCellM, dx = px - l.place[0];
            for (int z = std::max(0, iz - reach); z <= std::min(kN - 1, iz + reach + 1); ++z)
            {
                const float pz = map.origin[1] + (float(z) + 0.5f) * kCellM, dz = pz - l.place[2];
                const float flat2 = dx * dx + dz * dz;
                if (flat2 >= kReachM * kReachM)
                    continue;
                const float ground = map.plane[0] + map.plane[1] * px + map.plane[2] * pz;
                const float level = dx * l.way[0] + dz * l.way[2];
                for (int k = 0; k < kSlices; ++k)
                {
                    const float dy = ground + heights[k] - l.place[1];
                    const float r = std::sqrt(flat2 + dy * dy);
                    if (r >= kReachM)
                        continue;
                    const float f = r / kTableStepM;
                    const size_t i = size_t(f);
                    float w = table[i] + (table[i + 1] - table[i]) * (f - float(i));
                    if (one_way)
                        w *= kBack + (1.0f - kBack) * std::max(0.0f, (level + dy * l.way[1]) / std::max(r, 1e-3f));
                    float *cell = map.rgb.data() + ((size_t(k) * kN + size_t(x)) * kN + size_t(z)) * 3;
                    cell[0] += w * l.power[0];
                    cell[1] += w * l.power[1];
                    cell[2] += w * l.power[2];
                }
            }
        }
    }
    };
    threads = std::max(1, std::min(threads, kN / 8));
    if (threads == 1)
        return rows(0, kN);
    std::vector<std::thread> pool;
    for (int t = 1; t < threads; ++t)
        pool.emplace_back(rows, kN * t / threads, kN * (t + 1) / threads);
    rows(0, kN / threads);
    for (std::thread &t : pool)
        t.join();
}

// The map around (cx, cz) of the lights.
inline void build(const std::vector<Light> &lights, float cx, float cz, Map &map, int threads = 1)
{
    prepare(lights, cx, cz, map);
    splat(lights, map, threads);
}

// ---- What the shaders read (tools/patch_dxil.py, GLOW_*): a header of kHeaderBytes, then per slice, x, z four
// words: the cell's value and its neighbours' at (x+1, z), (x, z+1), (x+1, z+1) (the edge's own again), so one load
// gives a bilinear lookup's corners. A value: 9 bits each of red, green, blue (bits 0, 9, 18) times
// 2^(exponent - kPackBias), the exponent (0 to kPackMaxExp) in bits 27-31.
constexpr uint32_t kMagic = 0x574F4C47;  // "GLOW"
constexpr uint32_t kHeaderBytes = 64;
constexpr uint32_t kDataBytes = uint32_t(kSlices) * kN * kN * 16;
constexpr int kPackBias = 15, kPackMaxExp = 14;  // (exponents 0-14: no word is a NaN's pattern as a float)

inline uint32_t pack_rgb(const float *rgb)
{
    const float top = std::max(rgb[0], std::max(rgb[1], rgb[2]));
    if (!(top > 0.0f))
        return 0;
    int e;
    std::frexp(top, &e);                       // top = m 2^e, m in [0.5, 1)
    e = std::clamp(e - 9 + kPackBias, 0, kPackMaxExp);  // (511 at most for the largest; brighter than 255: clamped)
    const float scale = std::ldexp(1.0f, kPackBias - e);
    uint32_t w = uint32_t(e) << 27;
    for (int c = 0; c < 3; ++c)
        w |= uint32_t(std::clamp(std::lround(rgb[c] * scale), 0l, 511l)) << (9 * c);
    return w;
}
inline void unpack_rgb(uint32_t w, float *rgb)
{
    const float scale = std::ldexp(1.0f, int(w >> 27) - kPackBias);
    for (int c = 0; c < 3; ++c)
        rgb[c] = float((w >> (9 * c)) & 511u) * scale;
}

// The header: (kMagic, serial, strength, 0), the anchor's key (4 words), the plane (3 floats, 0), the anchor's place
// at the build (3 floats, 0). The map's origin is the build's camera less half the map: in the place's frame at the
// build (-kN kCellM / 2 in x and z).
// before, before_serial: the anchor light of the map before and its serial, when this map takes a nearer one: its
// place at this read goes to the header's spare words (3, 11, 15), its serial to the serial word's high half, so
// the shader keeps the glow until the new anchor has written its place.
inline std::vector<uint32_t> pack(const Map &map, uint32_t serial, float strength, const Light &anchor,
                                  const Light *before = nullptr, uint32_t before_serial = 0)
{
    std::vector<uint32_t> out((kHeaderBytes + kDataBytes) / 4, 0u);
    out[0] = kMagic;
    out[1] = serial;
    std::memcpy(&out[2], &strength, 4);
    std::memcpy(&out[4], anchor.key, 16);
    std::memcpy(&out[8], map.plane, 12);
    std::memcpy(&out[12], anchor.place, 12);
    if (before != nullptr && before_serial != 0)
    {
        out[1] = (serial & 0xFFFFu) | (before_serial & 0xFFFFu) << 16;
        std::memcpy(&out[3], &before->place[0], 4);
        std::memcpy(&out[11], &before->place[1], 4);
        std::memcpy(&out[15], &before->place[2], 4);
    }
    if (map.rgb.size() != size_t(kSlices) * kN * kN * 3)
        return out;
    const auto at = [&](int k, int x, int z) {
        return pack_rgb(map.rgb.data() + ((size_t(k) * kN + size_t(std::min(x, kN - 1))) * kN + size_t(std::min(z, kN - 1))) * 3);
    };
    uint32_t *w = out.data() + kHeaderBytes / 4;
    for (int k = 0; k < kSlices; ++k)
        for (int x = 0; x < kN; ++x)
            for (int z = 0; z < kN; ++z, w += 4)
            {
                w[0] = at(k, x, z);
                w[1] = at(k, x + 1, z);
                w[2] = at(k, x, z + 1);
                w[3] = at(k, x + 1, z + 1);
            }
    return out;
}

// The light the vertex shader can tell from every other: the nearest to the camera whose key no other light has
// (nullptr: none).
inline const Light *pick_anchor(const std::vector<Light> &lights)
{
    std::map<std::array<uint32_t, 4>, int> seen;
    const auto key_of = [](const Light &l) { return std::array<uint32_t, 4>{l.key[0], l.key[1], l.key[2], l.key[3]}; };
    for (const Light &l : lights)
        ++seen[key_of(l)];
    seen[{0u, 0u, 0u, 0u}] = 2;  // (a lamp: no vertex shader writes its place)
    const Light *best = nullptr;
    float best_d = 0.0f;
    for (const Light &l : lights)
    {
        const float d = l.place[0] * l.place[0] + l.place[2] * l.place[2];
        if (seen[key_of(l)] == 1 && (best == nullptr || d < best_d))
            best = &l, best_d = d;
    }
    return best;
}
inline const Light *find_key(const std::vector<Light> &lights, const uint32_t *key)
{
    for (const Light &l : lights)
        if (std::memcmp(l.key, key, 16) == 0)
            return &l;
    return nullptr;
}
// The lights' fingerprint, whatever the camera's place: their keys and powers (FNV-1a, in the records' order: sorted).
inline uint64_t fingerprint(const std::vector<Light> &lights)
{
    uint64_t h = 1469598103934665603ull;
    const auto mix = [&](const void *p, size_t n) {
        for (size_t i = 0; i < n; ++i)
            h = (h ^ static_cast<const uint8_t *>(p)[i]) * 1099511628211ull;
    };
    for (const Light &l : lights)
        mix(l.key, 16), mix(l.power, 12);
    return h;
}
}  // namespace glow_map
