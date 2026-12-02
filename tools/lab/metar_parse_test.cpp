// The METAR parsers (addon/src/haze_mapping.h parse_metar_json, parse_metar_raw) and the cloud
// anchoring built from it (cloud_anchor.h): cloud layers an automatic station
// reports without a base (FEW///CB). The sim sends those with alt 0, like a
// real FEW000; their base comes from the dew-point spread instead.
// Run by tools/test_metar_parse.py; exits 1 on a failure.

#include "activesky.h"
#include "cloud_anchor.h"
#include "cloud_stations.h"
#include "haze_mapping.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <string>
#include <vector>

namespace
{
int g_failures = 0;

void check(bool ok, const std::string &what)
{
    std::printf("%s %s\n", ok ? "ok  " : "FAIL", what.c_str());
    g_failures += !ok;
}

// The EFB app's message, shaped as the sim's Metar object (build/logs/metar_json.log).
std::string message(const std::string &raw, const std::string &layers, const std::string &temp, const std::string &dew)
{
    return "{\"time\":\"2026-10-25T11:50:00.000Z\",\"lat\":50.86,\"lon\":7.14,\"ident\":null,\"metar\":{"
           "\"__Type\":\"Metar\",\"cavok\":false,\"dew\":" + dew + ",\"icao\":\"EDDK\",\"layers\":[" + layers +
           "],\"metarString\":\"" + raw + "\",\"phenomena\":[],\"temp\":" + temp +
           ",\"vis\":9999,\"visUnits\":0,\"flightCategory\":0}}";
}

std::string layer(int alt, int cover, int type)
{
    return "{\"__Type\":\"Clouds\",\"alt\":" + std::to_string(alt) + ",\"cover\":" + std::to_string(cover) +
           ",\"tempo\":false,\"type\":" + std::to_string(type) + "}";
}
} // namespace

int main()
{
    // EDDK 251150Z: FEW041 and a CB without a base; 14/06, spread 8 C -> 8 * 410 = 3280 ft
    {
        const haze::Metar m = haze::parse_metar_json(message(
            "METAR EDDK 251150Z AUTO 26019G30KT 9999 VCSH FEW041 FEW///CB 14/06 Q1000 RESHRA TEMPO SHRA",
            layer(41, 3, -1) + "," + layer(0, 3, 1), "14", "6"));
        check(m.layers.size() == 2, "EDDK: two layers");
        check(m.layers.size() == 2 && m.layers[0].base_ft == 4100.0 && !m.layers[0].base_estimated,
              "EDDK: FEW041 as reported");
        check(m.layers.size() == 2 && m.layers[1].base_ft == 3280.0 && m.layers[1].base_estimated &&
                  m.layers[1].type == 1,
              "EDDK: FEW///CB at 3280 ft, estimated");
        check(m.low_layer_ft == 3280.0, "EDDK: the haze's lowest layer is the estimated base, not 0");
        check(m.report_min == 25 * 1440 + 11 * 60 + 50, "EDDK: report time 251150Z");
        const anchor::Anchor a = anchor::from_metar(m, 50.866, 7.143, 77.0, 14.0);
        bool cb_ok = false;
        for (const anchor::Layer &l : a.layers)
        {
            std::printf("     anchored: %s %.0f-%.0f m\n", l.name.c_str(), l.base_m, l.top_m);
            if (l.name.find("CB cumulonimbus (base estimated)") != std::string::npos)
                cb_ok = std::abs(l.base_m - (77.0 + 3280.0 * 0.3048)) < 1.0;
        }
    {
        // Report times dated by the sim's clock (issue #39: a station's month-old report looked newest).
        const auto day = [](int y, int mo, int d) {
            return int64_t(std::chrono::sys_days{std::chrono::year{y} / mo / d}.time_since_epoch().count()) * 1440;
        };
        const int64_t nov10 = haze::clock_minutes(2026, 314, 69307);  // (weather.log: UTC day 314 69307 s)
        check(nov10 == day(2026, 11, 10) + 19 * 60 + 15, "clock: day 314 of 2026, 69307 s is 10 Nov 19:15");
        check(haze::clock_minutes(2028, 60, 0) == day(2028, 2, 29), "clock: day 60 of 2028 is 29 Feb");
        check(haze::clock_minutes(0, 0, 0) == -1 && haze::clock_minutes(2026, 314, -5) == -1, "clock: nonsense is -1");
        const int64_t now = day(2026, 11, 11) + 1 * 60 + 42;  // KLAX, 11 Nov 01:42Z
        const auto at = [](int dd, int hh, int mm) { return dd * 1440 + hh * 60 + mm; };
        check(haze::report_time(at(11, 0, 53), now) == day(2026, 11, 11) + 53, "report: 110053Z is today's");
        check(haze::report_time(at(10, 18, 53), now) == day(2026, 11, 10) + 18 * 60 + 53, "report: yesterday's");
        check(haze::report_time(at(25, 13, 0), now) == day(2026, 10, 25) + 13 * 60,
              "report: 251300Z on the 11th is October's, not two weeks ahead");
        check(haze::report_time(at(11, 2, 30), now) == day(2026, 11, 11) + 2 * 60 + 30,
              "report: 48 min after the clock is still today's (a clock a little behind)");
        check(haze::report_time(at(11, 2, 50), now) == day(2026, 10, 11) + 2 * 60 + 50,
              "report: more than an hour after the clock is last month's");
        const int64_t dec1 = day(2026, 12, 1) + 50;  // 1 Dec 00:50Z
        check(haze::report_time(at(30, 23, 0), dec1) == day(2026, 11, 30) + 23 * 60,
              "report: across a month's end, the 30th's is 1 h 50 min old, not newer");
        check(haze::report_time(at(31, 23, 0), dec1) == day(2026, 10, 31) + 23 * 60,
              "report: a 31st on 1 Dec (November has 30) is October's");
        check(haze::report_time(at(29, 12, 0), day(2028, 3, 1)) == day(2028, 2, 29) + 12 * 60,
              "report: 29 Feb in a leap year");
        check(haze::report_time(-1, now) == -1 && haze::report_time(at(11, 0, 53), -1) == -1,
              "report: without a time or a clock, -1");
        // The stale check as the feed makes it: the newest report is the latest dated one, and October's
        // 25th doesn't become it.
        const int64_t current = haze::report_time(at(11, 0, 53), now), old = haze::report_time(at(25, 13, 0), now);
        const int64_t newest = std::max(current, old);
        check(newest == current && newest - old > haze::kStaleReportMin && newest - current == 0,
              "stale: October's report is stale, today's isn't");
        // Historical weather (the sim at 12 Nov 15:01; 2026-11-13 at LOWI): the sim's own reports are current,
        // today's first ones are last month's, and more than 20 days older than the clock: stale outright.
        const int64_t hist = day(2026, 11, 12) + 15 * 60 + 1;
        const int64_t own = haze::report_time(at(12, 14, 50), hist), live = haze::report_time(at(13, 12, 50), hist);
        check(own == day(2026, 11, 12) + 14 * 60 + 50, "historical: the sim's 121450Z is its own day's");
        check(live == day(2026, 10, 13) + 12 * 60 + 50 && hist - live > haze::kReportMaxAgeMin,
              "historical: today's 131250Z is last month's: stale whatever comes first");
        check(hist - own <= haze::kStaleReportMin, "historical: the sim's own report is current");
        // And back to live weather (the clock now 13 Nov 13:40): yesterday's reports that still come in are
        // yesterday's, hours older than today's newest.
        const int64_t back = day(2026, 11, 13) + 13 * 60 + 40;
        const int64_t late = haze::report_time(at(12, 14, 50), back), fresh = haze::report_time(at(13, 13, 20), back);
        check(late == day(2026, 11, 12) + 14 * 60 + 50 && fresh - late > haze::kStaleReportMin &&
                  back - fresh <= haze::kStaleReportMin,
              "back to live: yesterday's 121450Z is stale against today's 131320Z, which is current");    }
        check(cb_ok, "EDDK: the CB anchored from ~1077 m MSL, named as estimated");
        bool none_low = true;
        for (const anchor::Layer &l : a.layers)
            none_low = none_low && l.base_m > 500.0f;
        check(none_low, "EDDK: no anchored cloud from the ground");
    }
    // a real surface base (FEW000) stays at 0
    {
        const haze::Metar m = haze::parse_metar_json(
            message("METAR EDDK 250550Z 00000KT 0800 FG FEW000 BKN010 05/05 Q1020", layer(0, 3, -1) + "," + layer(10, 5, -1),
                    "5", "5"));
        check(m.layers.size() == 2 && m.layers[0].base_ft == 0.0 && !m.layers[0].base_estimated,
              "FEW000: a real surface base kept at 0");
    }
    // without a base and without a temperature: the layer is left out
    {
        const haze::Metar m = haze::parse_metar_json(
            message("METAR EDDK 251150Z AUTO 26019KT 9999 SCT///TCU BKN045 /////// Q1000", layer(0, 4, 0) + "," + layer(45, 5, -1),
                    "-2147483648", "-2147483648"));
        check(m.layers.size() == 1 && m.layers[0].base_ft == 4500.0, "SCT///TCU without a temperature: left out");
    }
    // the estimate's limits: saturated air (spread 0) -> 500 ft; BKN/// without a type too
    {
        const haze::Metar m = haze::parse_metar_json(
            message("METAR EDDK 251150Z AUTO 20005KT 4000 -RA BKN/// 12/12 Q1005", layer(0, 5, -1), "12", "12"));
        check(m.layers.size() == 1 && m.layers[0].base_ft == 500.0 && m.layers[0].base_estimated,
              "BKN/// at spread 0: 500 ft, the estimate's floor");
    }
    // two layers of the same cover, one without a base, in either order
    {
        const haze::Metar m = haze::parse_metar_json(
            message("METAR EDDK 251150Z AUTO 26019KT 9999 FEW///CB FEW041 16/06 Q1000", layer(0, 3, 1) + "," + layer(41, 3, -1),
                    "16", "6"));
        check(m.layers.size() == 2 && m.layers[0].base_ft == 4100.0 && m.layers[0].base_estimated &&
                  m.layers[1].base_ft == 4100.0 && !m.layers[1].base_estimated,
              "FEW///CB before FEW041: the CB estimated (spread 10 -> 4100 ft), FEW041 as reported");
    }

    // The in-cloud fog's floor (cloud_stations.h fog_floor_agl_m): where the report puts the bottom of its clouds
    {
        const auto floor_of = [](const std::string &raw, const std::string &layers) {
            return anchor::fog_floor_agl_m(haze::parse_metar_json(message(raw, layers, "8", "7")));
        };
        const auto near = [](double a, double b) { return std::abs(a - b) < 1e-6; };
        // EDDF 111320Z: the report behind issue (fly-through fog on the ground under OVC004 with 2,900 m of mist)
        check(near(floor_of("METAR EDDF 111320Z AUTO 28004KT 240V320 2900 -RADZ BR OVC004 08/07 Q1002 NOSIG",
                            layer(4, 6, -1)), 400.0 * 0.3048),
              "EDDF OVC004: the floor 400 ft above the station");
        check(near(floor_of("METAR LIPE 111520Z VRB02KT 1600 -RA BR BKN004 BKN010 11/11 Q1007",
                            layer(10, 5, -1) + "," + layer(4, 5, -1)), 400.0 * 0.3048),
              "LIPE BKN004 BKN010: the lowest layer, whatever the order");
        const haze::Metar vv = haze::parse_metar_json(message("METAR EDDF 111520Z AUTO VRB02KT 0200 FG VV002 08/08 Q1001",
                                                              "", "8", "8"));
        check(vv.obscured && vv.vertical_vis_ft == 200.0 && !vv.clouds_reported && near(anchor::fog_floor_agl_m(vv), 200.0 * 0.3048),
              "VV002: obscured, the floor at the vertical visibility (200 ft)");
        check(near(floor_of("METAR EDDF 111520Z AUTO VRB02KT 0100 FG VV/// 08/08 Q1001", ""), 0.0),
              "VV///: the floor at the ground");
        check(near(floor_of("METAR EDDM 091050Z 09004KT 9999 NSC 07/05 Q1019", ""), 5000.0 * 0.3048),
              "NSC: no cloud below 5,000 ft");
        const haze::Metar cb = haze::parse_metar_json(
            message("METAR EDDK 251150Z AUTO 26019KT 9999 FEW///CB 14/06 Q1000", layer(0, 3, 1), "14", "6"));
        check(near(anchor::fog_floor_agl_m(cb), 3280.0 * 0.3048), "only an estimated base (FEW///CB): that one");
        check(std::isnan(floor_of("METAR EDDK 251150Z AUTO 26019KT 9999 14/06 Q1000", "")),
              "no sky condition: no floor");
    }
    // Active Sky's reports as text (parse_metar_raw) read as the sim's JSON of the same report does
    {
        const std::string raw =
            "METAR EDDK 251150Z AUTO 26019G30KT 9999 VCSH FEW041 FEW///CB 14/06 Q1000 RESHRA TEMPO SHRA";
        const haze::Metar j = haze::parse_metar_json(message(raw, layer(41, 3, -1) + "," + layer(0, 3, 1), "14", "6"));
        const haze::Metar r = haze::parse_metar_raw(raw);
        bool same_layers = r.layers.size() == j.layers.size();
        for (size_t i = 0; same_layers && i < r.layers.size(); ++i)
            same_layers = r.layers[i].base_ft == j.layers[i].base_ft && r.layers[i].cover == j.layers[i].cover &&
                          r.layers[i].type == j.layers[i].type &&
                          r.layers[i].base_estimated == j.layers[i].base_estimated;
        check(r.valid && r.icao == "EDDK" && r.report_min == j.report_min, "raw EDDK: station and report time");
        check(same_layers && r.low_layer_ft == j.low_layer_ft, "raw EDDK: layers as from the JSON");
        check(r.temp_c == 14.0 && r.dew_c == 6.0 && r.vis_m == 9999.0 && r.vis_open, "raw EDDK: 14/06, 9999");
        check(!r.precip && !r.thunder && r.clouds_reported, "raw EDDK: VCSH, RESHRA and TEMPO SHRA not at the station");
    }
    {
        const haze::Metar m = haze::parse_metar_raw("EGLL 291550Z COR AUTO 05006KT 010V080 9999 OVC022 06/01 Q1028 NOSIG");
        check(m.valid && m.icao == "EGLL" && m.layers.size() == 1 && m.layers[0].cover == 6 &&
                  m.layers[0].base_ft == 2200.0 && std::isnan(m.low_layer_ft),
              "raw EGLL (Active Sky): OVC022, no FEW-BKN layer for the haze");
    }
    {
        const haze::Metar m = haze::parse_metar_raw(
            "KSNA 040808Z 00000KT 10SM 22/17 A2988 RMK AS DEPICTED\r\n(Cloned by: KSNA, closest weather station)");
        check(m.valid && m.icao == "KSNA" && m.raw == "KSNA 040808Z 00000KT 10SM 22/17 A2988 RMK AS DEPICTED",
              "raw KSNA: the clone note cut off");
        check(std::abs(m.vis_m - 16093.44) < 0.01 && m.vis_open && m.temp_c == 22.0 && m.dew_c == 17.0 &&
                  m.layers.empty() && !m.clouds_reported,
              "raw KSNA: 10SM, 22/17, no sky condition");
    }
    {
        const haze::Metar m = haze::parse_metar_raw("KJFK 291551Z 18012KT 1 1/2SM R04R/5000VP6000FT -TSRA BR "
                                                    "BKN008 OVC015CB M02/M04 A2992 RMK AO2");
        check(std::abs(m.vis_m - 1.5 * 1609.344) < 0.01 && !m.vis_open, "raw KJFK: 1 1/2SM");
        check(m.thunder && m.precip && m.mist && !m.fog, "raw KJFK: -TSRA BR");
        check(m.temp_c == -2.0 && m.dew_c == -4.0, "raw KJFK: M02/M04");
        check(m.layers.size() == 2 && m.layers[1].type == 1 && m.low_layer_ft == 800.0, "raw KJFK: BKN008 OVC015CB");
    }
    {
        const haze::Metar m = haze::parse_metar_raw("LIRF 291550Z 22008KT CAVOK 18/09 Q1021 NOSIG");
        check(m.cavok && m.vis_m == 10000.0 && m.vis_open && m.no_significant_cloud && m.clouds_reported,
              "raw LIRF: CAVOK");
    }
    {
        const haze::Metar m = haze::parse_metar_raw("OMDB 291550Z 31010KT 2000 DU HZ VCTS VV/// 35/12 Q1008");
        check(m.vis_m == 2000.0 && m.dust && m.haze && m.thunder_vicinity && !m.thunder && !m.clouds_reported,
              "raw OMDB: DU HZ, VCTS near, VV obscured");
    }
    {
        const haze::Metar m = haze::parse_metar_raw("KDEN 291553Z P6SM M1/4SM FG");
        check(m.vis_open && std::abs(m.vis_m - 6 * 1609.344) < 0.01 && m.fog,
              "raw: P6SM is at least 6 SM; a second visibility ignored");
        check(!haze::parse_metar_raw("ICAO not recognized").valid && !haze::parse_metar_raw("EDDK not available").valid,
              "raw: an answer without a report time (Active Sky's unknown station) isn't a METAR");
        const haze::Metar bom = haze::parse_metar_raw("\xEF\xBB\xBF \r\nEGLL 291450Z 1/0SM OVC022 08/06\r\n(Cloned by: x)");
        check(bom.valid && bom.icao == "EGLL" && bom.raw.rfind("EGLL", 0) == 0 && bom.layers.size() == 1 &&
                  std::isnan(bom.vis_m),
              "raw: a byte order mark and leading blank lines are skipped, a zero denominator unreported");
    }
    {
        // VV as the JSON path reads it (main's obscured sky and vertical visibility; the in-cloud fog's floor)
        const std::string raw = "METAR EDDF 111520Z AUTO VRB02KT 0200 FG VV002 08/08 Q1001";
        const haze::Metar r = haze::parse_metar_raw(raw);
        const haze::Metar j = haze::parse_metar_json(message(raw, "", "8", "8"));
        check(r.obscured && r.vertical_vis_ft == 200.0 && !r.clouds_reported && r.obscured == j.obscured &&
                  r.vertical_vis_ft == j.vertical_vis_ft && anchor::fog_floor_agl_m(r) == anchor::fog_floor_agl_m(j),
              "raw VV002: obscured at 200 ft, its fog floor as from the JSON");
        const haze::Metar z = haze::parse_metar_raw("EDDF 111520Z AUTO VRB02KT 0100 FG VV/// 08/08 Q1001");
        check(z.obscured && z.vertical_vis_ft == 0.0, "raw VV///: obscured to the ground");
    }
    // Whether Active Sky feeds the sim (activesky.h): its mode's time, near the sim's clock or moving (2026-12-02: its
    // API answered 200 with no sim at all, the mode then at its last session's time)
    {
        const int64_t dec2 = haze::clock_minutes(2026, 336, 11 * 3600 + 48 * 60);  // the sim's clock, 2 Dec 11:48Z
        const int64_t now = activesky::mode_minutes("Live Real time mode (2026/12/2 1146z)");
        const int64_t old = activesky::mode_minutes("Live Real time mode (2026/10/26 1200z)");
        check(now == dec2 - 2 && old == haze::clock_minutes(2026, 299, 12 * 3600), "Active Sky: its mode's time read");
        check(activesky::mode_minutes("Historical mode (2024/1/15 0930z)") == haze::clock_minutes(2024, 15, 9.5 * 3600) &&
                  activesky::mode_minutes("Live Real time mode") == -1 &&
                  activesky::mode_minutes("Live Real time mode (2026/2/30 1200z)") == -1,
              "Active Sky: another mode's time; none, or not a date: -1");
        check(activesky::feeds(now, dec2, false) && !activesky::feeds(old, dec2, false),
              "Active Sky: connected (its time the sim's) feeds; its last session's time doesn't");
        check(activesky::feeds(old, dec2, true) && !activesky::feeds(now, -1, false) && !activesky::feeds(-1, dec2, false),
              "Active Sky: a time that moves feeds (historic weather on another clock); no clock, no time: not by time");
        check(activesky::feeds(dec2 + activesky::kInSyncMin, dec2, false) &&
                  !activesky::feeds(dec2 - activesky::kInSyncMin - 1, dec2, false),
              "Active Sky: within kInSyncMin of the sim's clock either way");
    }
    // Its passive mode, from its options file (activesky.h passive_mode; the layout of 2 Dec 2026, CRLF lines)
    {
        const std::string head = "[General options]\r\nFSVersion=MSFS\r\nAutomaticDownloads=1\r\n[Audio options]\r\n"
                                 "VoiceATIS=0\r\n[Simulator depiction options]\r\nSmoothingRatePercent=8\r\n"
                                 "CloudDensityAdjustment=80\r\n";
        const std::string tail = "[Wind options (and effects)]\r\nMaximumSurfaceWindSpeed=100\r\n";
        check(activesky::passive_mode(head + "PassiveDepictionMode=1\r\n" + tail) &&
                  activesky::passive_mode(head + "PassiveDepictionMode = 1 \r\n"),
              "Active Sky: passive mode on");
        check(!activesky::passive_mode(head + "PassiveDepictionMode=0\r\n" + tail) && !activesky::passive_mode(head + tail) &&
                  !activesky::passive_mode("") &&
                  !activesky::passive_mode("[Audio options]\r\nPassiveDepictionMode=1\r\n" + head + tail),
              "Active Sky: passive mode off, unset, no file, or the key in another section");
    }

    std::printf("%s\n", g_failures ? "FAILED" : "all checks passed");
    return g_failures ? 1 : 0;
}
