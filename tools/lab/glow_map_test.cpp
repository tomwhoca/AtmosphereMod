// tools/test_glow_map.py: glow_map_test <capture's _light_points.bin> <out.f32>
// Writes: lights (count as a float), then each light's 13 words, then the plane (3), origin (2), the map, the
// anchor's index (a float, -1 none), then the packed words (serial 7, strength 0.5).
#include "../../addon/src/glow_map.h"

#include <chrono>
#include <cstdio>
#include <fstream>
#include <iostream>

int main(int argc, char **argv)
{
    if (argc < 3)
        return 2;
    std::ifstream in(argv[1], std::ios::binary);
    std::vector<char> bytes((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    std::vector<uint32_t> words(bytes.size() / 4);
    std::memcpy(words.data(), bytes.data(), words.size() * 4);
    const auto lights = glow_map::lights_from_records(words.data(), words.size() / glow_map::kRecordWords);
    {
        // The lamps' memory: the same lamps from another camera place and by another reference aren't new; a half
        // of them seen first, then all: all; out of reach: forgotten.
        std::vector<glow_map::Light> lamps;
        for (const auto &l : lights)
            if (!glow_map::has_key(l) && std::hypot(l.place[0], l.place[2]) < 2000.0f)
                lamps.push_back(l);
        glow_map::LampMemory memory;
        const float ref[3] = {10.0f, -30.0f, 20.0f}, step[3] = {300.25f, 1.5f, -200.75f};
        const std::vector<glow_map::Light> half(lamps.begin(), lamps.begin() + lamps.size() / 2);
        const size_t n0 = memory.merge(half, ref).size(), n1 = memory.merge(lamps, ref).size();
        memory.clear();
        const size_t n2 = memory.merge(lamps, ref).size();
        auto moved = lamps;
        float ref2[3];
        for (int c = 0; c < 3; ++c)
            ref2[c] = ref[c] - step[c];
        for (auto &l : moved)
            for (int c = 0; c < 3; ++c)
                l.place[c] -= step[c];
        const auto back = memory.merge(moved, ref2);
        float worst = 0.0f;
        for (size_t i = 0; i < back.size() && i < moved.size(); ++i)
            for (int c = 0; c < 3; ++c)
                worst = std::max(worst, std::abs(back[i].place[c] - moved[i].place[c]));
        const float d[3] = {7.0f, 0.5f, -3.0f}, ref3[3] = {ref2[0] - d[0], ref2[1] - d[1], ref2[2] - d[2]};
        memory.shift(d);
        const size_t n3 = memory.merge(moved, ref3).size();
        const float far_ref[3] = {9000.0f, 0.0f, 0.0f};
        const size_t n4 = memory.merge({}, far_ref).size();
        // (n1: a lamp of the second half within half a metre of its like in the first counts as seen: a few)
        if (!lamps.empty() && (n0 != half.size() || n1 > lamps.size() || n1 * 100 < lamps.size() * 97 || n2 != lamps.size() ||
                               back.size() != lamps.size() || worst > 0.01f || n3 != lamps.size() || n4 != 0))
        {
            std::fprintf(stderr, "the lamps' memory: %zu of %zu, %zu of %zu, %zu, %.3f m, %zu, %zu\n", n0, half.size(), n1,
                         lamps.size(), back.size(), double(worst), n3, n4);
            return 3;
        }
    }
    glow_map::Map map;
    const auto t0 = std::chrono::steady_clock::now();
    glow_map::build(lights, 0.0f, 0.0f, map);
    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    {
        // Shared among threads: the same map to the bit. Built of a part of the lights, the rest added: the same
        // but for the sums' order.
        glow_map::Map threaded, parts;
        const auto t1 = std::chrono::steady_clock::now();
        glow_map::build(lights, 0.0f, 0.0f, threaded, 4);
        const double ms4 = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t1).count();
        const std::vector<glow_map::Light> first(lights.begin(), lights.begin() + lights.size() * 2 / 3),
            rest(lights.begin() + lights.size() * 2 / 3, lights.end());
        glow_map::prepare(lights, 0.0f, 0.0f, parts);
        glow_map::splat(first, parts, 3);
        glow_map::splat(rest, parts);
        float most = 0.0f, off = 0.0f;
        for (size_t i = 0; i < map.rgb.size(); ++i)
        {
            most = std::max(most, map.rgb[i]);
            off = std::max(off, std::abs(parts.rgb[i] - map.rgb[i]));
        }
        const bool same = threaded.rgb.size() == map.rgb.size() &&
                          std::memcmp(threaded.rgb.data(), map.rgb.data(), map.rgb.size() * 4) == 0 &&
                          std::memcmp(threaded.plane, map.plane, 12) == 0;
        if (!same || !(off <= 1e-5f * most))
        {
            std::fprintf(stderr, "the map in parts: threaded the same %d, added later off by %g of %g\n", int(same),
                         double(off), double(most));
            return 4;
        }
        std::cout << "4 threads: " << ms4 << " ms, the same map; in two parts: off by " << off / std::max(most, 1e-30f)
                  << " of its brightest\n";
    }
    std::ofstream out(argv[2], std::ios::binary);
    const float n = float(lights.size());
    out.write(reinterpret_cast<const char *>(&n), 4);
    out.write(reinterpret_cast<const char *>(lights.data()), std::streamsize(lights.size() * sizeof(glow_map::Light)));
    out.write(reinterpret_cast<const char *>(map.plane), 12);
    out.write(reinterpret_cast<const char *>(map.origin), 8);
    out.write(reinterpret_cast<const char *>(map.rgb.data()), std::streamsize(map.rgb.size() * 4));
    const glow_map::Light *anchor = glow_map::pick_anchor(lights);
    const float index = anchor ? float(anchor - lights.data()) : -1.0f;
    out.write(reinterpret_cast<const char *>(&index), 4);
    if (anchor)
    {
        const auto packed = glow_map::pack(map, 7, 0.5f, *anchor);
        out.write(reinterpret_cast<const char *>(packed.data()), std::streamsize(packed.size() * 4));
    }
    std::cout << lights.size() << " lights, built in " << ms << " ms\n";
    return 0;
}
