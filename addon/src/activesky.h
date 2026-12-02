// Active Sky as a weather engine, through the local web API it serves while
// running (http://localhost:19285/ActiveSky/API/).

#pragma once

#include "weather_engine.h"

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <regex>
#include <sstream>
#include <string>
#include <utility>

namespace activesky
{
// Whether Active Sky feeds the sim (2026-12-02, Active Sky with MSFS 2024): its API answers whenever it runs, connected
// or not (GetCurrentConditions 200 either way), but its mode names its time, "Live Real time mode (2026/12/2 1146z)":
// the sim's while it's connected, frozen at its last session otherwise (2026/10/26 1200z with no sim). It feeds the
// sim when that time is within kInSyncMin of the sim's clock, or (historic weather on a clock that differs) moved
// within kMovedMs.
constexpr int64_t kInSyncMin = 180;
constexpr uint64_t kMovedMs = 15 * 60 * 1000;

// The time in Active Sky's mode text, "... (YYYY/M/D HHMMz)", in minutes since 1970; -1 without one.
inline int64_t mode_minutes(const std::string &mode)
{
    static const std::regex time("\\(([0-9]{4})/([0-9]{1,2})/([0-9]{1,2}) ([0-2][0-9])([0-5][0-9])z\\)");
    std::smatch m;
    if (!std::regex_search(mode, m, time))
        return -1;
    using namespace std::chrono;
    const year_month_day date{year{std::stoi(m[1])}, month{static_cast<unsigned>(std::stoi(m[2]))},
                              day{static_cast<unsigned>(std::stoi(m[3]))}};
    if (!date.ok())
        return -1;
    return int64_t(sys_days{date}.time_since_epoch().count()) * 1440 + std::stoi(m[4]) * 60 + std::stoi(m[5]);
}

// Whether it feeds the sim: its mode's time (mode_minutes) near the sim's clock (minutes since 1970; -1 unknown), or
// its time moved lately.
inline bool feeds(int64_t mode_min, int64_t clock_min, bool moved_lately)
{
    return (mode_min >= 0 && clock_min >= 0 && std::llabs(mode_min - clock_min) <= kInSyncMin) || moved_lately;
}

// Its passive mode ("passive simulator depiction mode", 2026-12-02): connected, it answers as when it injects, the same
// mode and a time that moves, but injects nothing, and the sim shows its own live weather (capture 1250: the
// weather-map generator). Only its options file tells: %APPDATA%\HiFi\AS_FS\Options\MSFSOptions.CFG,
// "PassiveDepictionMode=1" under "[Simulator depiction options]", saved as soon as it's switched.
inline bool passive_mode(const std::string &options)
{
    const auto trim = [](std::string s) {
        const size_t a = s.find_first_not_of(" \t\r\n"), b = s.find_last_not_of(" \t\r\n");
        return a == std::string::npos ? std::string() : s.substr(a, b - a + 1);
    };
    std::istringstream in(options);
    std::string line, section;
    while (std::getline(in, line))
    {
        line = trim(line);
        if (!line.empty() && line.front() == '[')
            section = line;
        else if (const size_t eq = line.find('=');
                 section == "[Simulator depiction options]" && eq != std::string::npos &&
                 trim(line.substr(0, eq)) == "PassiveDepictionMode")
            return trim(line.substr(eq + 1)) == "1";
    }
    return false;
}

class ActiveSky final : public engine::WeatherEngine
{
public:
    explicit ActiveSky(engine::Log log) : log_(std::move(log)) {}
    const char *name() const override { return "Active Sky"; }
    bool poll(int64_t clock_min) override;
    bool injecting() const override { return state_ == State::injecting; }
    std::optional<haze::Metar> depict(const haze::Metar &metar) override;

private:
    enum class State { absent, idle, passive, injecting };
    engine::Log log_;
    State state_ = State::absent;
    uint64_t next_poll_ms_ = 0;
    int64_t mode_min_ = -1;      // its mode's time at the last poll
    uint64_t moved_ms_ = 0;      // when that time last moved (GetTickCount64); 0 never
    std::string undepicted_logged_;  // the last station it couldn't depict, logged
};
} // namespace activesky
