#include "noaa_gfs.h"

#include "cloud_anchor.h"

#include <openjpeg.h>

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <winhttp.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace noaa_gfs
{
namespace
{
constexpr double kStepDeg = 0.25;
constexpr int kLonN = 1440;  // 0 .. 359.75 E
constexpr int kLatN = 721;   // -90 .. +90
constexpr size_t kGridPts = static_cast<size_t>(kLonN) * kLatN;

constexpr int kLevels = 19;
constexpr std::array<int, kLevels> kLevelMb = {
    1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200
};

struct GlobalData
{
    bool ready = false;
    int64_t cycle_utc_s = 0;
    int fcst_hr = -1;
    std::string run_tag;
    // [level * kGridPts + iy * kLonN + ix], iy=0 at 90S (-90), iy=720 at 90N (+90)
    std::vector<uint8_t> tcdc_pct;
    std::vector<float> hgt_m;
    bool has_prate = false;
    std::vector<float> prate_mmh;
};

std::mutex g_mutex;
std::condition_variable g_cv;
std::thread g_thread;
bool g_running = false;
bool g_active = false;
bool g_historical = false;
int64_t g_sim_utc_s = -1;
int64_t g_failed_cycle_utc_s = -1;
int g_failed_fcst_hr = -1;
ULONGLONG g_failed_tick = 0;
float g_scatter = 0.5f;
float g_cell_blend = 0.75f;
LogFn g_log;
GlobalData g_prev;
GlobalData g_next;
GlobalData g_prefetch;

void emit_log(const std::string &msg)
{
    if (g_log)
        g_log(msg);
}

// ---- Big-endian & GRIB2 helpers

uint16_t u16(const uint8_t *p)
{
    return (static_cast<uint16_t>(p[0]) << 8) | p[1];
}

uint32_t u32(const uint8_t *p)
{
    return (static_cast<uint32_t>(p[0]) << 24) | (static_cast<uint32_t>(p[1]) << 16) |
           (static_cast<uint32_t>(p[2]) << 8) | p[3];
}

int16_t s16_signmag(const uint8_t *p)
{
    const uint16_t v = u16(p);
    const int16_t mag = static_cast<int16_t>(v & 0x7FFFu);
    return (v & 0x8000u) ? -mag : mag;
}

int32_t s32_signmag(const uint8_t *p)
{
    const uint32_t v = u32(p);
    const int32_t mag = static_cast<int32_t>(v & 0x7FFFFFFFu);
    return (v & 0x80000000u) ? -mag : mag;
}

float f32_be(const uint8_t *p)
{
    const uint32_t v = u32(p);
    float f = 0.0f;
    std::memcpy(&f, &v, 4);
    return f;
}

// ---- OpenJPEG in-memory stream

struct MemStream
{
    const uint8_t *data = nullptr;
    size_t size = 0;
    size_t pos = 0;
};

OPJ_SIZE_T mem_read(void *buf, OPJ_SIZE_T nb, void *user)
{
    auto *m = static_cast<MemStream *>(user);
    if (m->pos >= m->size)
        return static_cast<OPJ_SIZE_T>(-1);
    const size_t avail = m->size - m->pos;
    const size_t n = std::min(static_cast<size_t>(nb), avail);
    std::memcpy(buf, m->data + m->pos, n);
    m->pos += n;
    return static_cast<OPJ_SIZE_T>(n);
}

OPJ_OFF_T mem_skip(OPJ_OFF_T nb, void *user)
{
    auto *m = static_cast<MemStream *>(user);
    if (nb < 0)
    {
        const size_t back = static_cast<size_t>(-nb);
        m->pos = (back > m->pos) ? 0 : (m->pos - back);
    }
    else
    {
        m->pos = std::min(m->size, m->pos + static_cast<size_t>(nb));
    }
    return static_cast<OPJ_OFF_T>(m->pos);
}

OPJ_BOOL mem_seek(OPJ_OFF_T nb, void *user)
{
    auto *m = static_cast<MemStream *>(user);
    if (nb < 0 || static_cast<size_t>(nb) > m->size)
        return OPJ_FALSE;
    m->pos = static_cast<size_t>(nb);
    return OPJ_TRUE;
}

bool decode_j2k(const uint8_t *src, size_t len, std::vector<int32_t> &out_samples)
{
    MemStream ms{ src, len, 0 };
    opj_stream_t *stream = opj_stream_default_create(OPJ_TRUE);
    if (!stream)
        return false;
    opj_stream_set_user_data(stream, &ms, nullptr);
    opj_stream_set_user_data_length(stream, static_cast<OPJ_UINT64>(len));
    opj_stream_set_read_function(stream, mem_read);
    opj_stream_set_skip_function(stream, mem_skip);
    opj_stream_set_seek_function(stream, mem_seek);

    opj_codec_t *codec = opj_create_decompress(OPJ_CODEC_J2K);
    if (!codec)
    {
        opj_stream_destroy(stream);
        return false;
    }
    opj_dparameters_t params;
    opj_set_default_decoder_parameters(&params);
    opj_setup_decoder(codec, &params);

    opj_image_t *image = nullptr;
    bool ok = opj_read_header(stream, codec, &image) && opj_decode(codec, stream, image) &&
              opj_end_decompress(codec, stream);
    if (ok && image && image->numcomps >= 1 && image->comps[0].data)
    {
        const size_t n = static_cast<size_t>(image->comps[0].w) * image->comps[0].h;
        out_samples.assign(image->comps[0].data, image->comps[0].data + n);
    }
    else
    {
        ok = false;
    }
    if (image)
        opj_image_destroy(image);
    opj_destroy_codec(codec);
    opj_stream_destroy(stream);
    return ok;
}

bool decode_grib2_message(const uint8_t *msg, size_t len, std::vector<float> &grid_out)
{
    if (len < 16 || std::memcmp(msg, "GRIB", 4) != 0)
        return false;

    uint32_t ni = 0, nj = 0;
    int32_t la1_udeg = 0, lo1_udeg = 0;
    uint8_t scan_mode = 0;
    uint32_t n_data = 0;
    uint16_t tmpl = 0;
    float ref_val = 0.0f;
    int16_t bin_scale = 0, dec_scale = 0;
    uint8_t nbits = 0;
    const uint8_t *bitmap = nullptr;
    size_t bitmap_len = 0;
    const uint8_t *sec7 = nullptr;
    size_t sec7_len = 0;

    size_t p = 16;
    while (p + 4 <= len)
    {
        if (std::memcmp(msg + p, "7777", 4) == 0)
            break;
        if (p + 5 > len)
            return false;
        const uint32_t sec_len = u32(msg + p);
        const uint8_t sec_num = msg[p + 4];
        if (sec_len < 5 || p + sec_len > len)
            return false;
        if (sec_num == 3 && sec_len >= 72)
        {
            ni = u32(msg + p + 30);
            nj = u32(msg + p + 34);
            la1_udeg = s32_signmag(msg + p + 46);
            lo1_udeg = s32_signmag(msg + p + 50);
            scan_mode = msg[p + 71];
        }
        else if (sec_num == 5 && sec_len >= 20)
        {
            n_data = u32(msg + p + 5);
            tmpl = u16(msg + p + 9);
            ref_val = f32_be(msg + p + 11);
            bin_scale = s16_signmag(msg + p + 15);
            dec_scale = s16_signmag(msg + p + 17);
            nbits = msg[p + 19];
        }
        else if (sec_num == 6 && sec_len >= 6)
        {
            if (msg[p + 5] == 0)
            {
                bitmap = msg + p + 6;
                bitmap_len = sec_len - 6;
            }
        }
        else if (sec_num == 7)
        {
            sec7 = msg + p + 5;
            sec7_len = sec_len - 5;
        }
        p += sec_len;
    }

    if (ni != kLonN || nj != kLatN || !sec7)
        return false;

    const double b_fac = std::ldexp(1.0, bin_scale);
    const double d_inv = std::pow(10.0, -static_cast<double>(dec_scale));
    std::vector<float> raw;

    if (nbits == 0)
    {
        raw.assign(n_data, static_cast<float>(ref_val * d_inv));
    }
    else if (tmpl == 40)
    {
        std::vector<int32_t> j2k;
        if (!decode_j2k(sec7, sec7_len, j2k) || j2k.size() < n_data)
            return false;
        raw.resize(n_data);
        for (size_t i = 0; i < n_data; ++i)
            raw[i] = static_cast<float>((ref_val + static_cast<double>(j2k[i]) * b_fac) * d_inv);
    }
    else if (tmpl == 0)
    {
        raw.resize(n_data);
        size_t bit_pos = 0;
        for (size_t i = 0; i < n_data; ++i)
        {
            uint32_t val = 0;
            for (uint8_t b = 0; b < nbits; ++b)
            {
                const size_t byte_i = bit_pos >> 3;
                const uint8_t bit_i = 7 - (bit_pos & 7);
                if (byte_i < sec7_len)
                    val = (val << 1) | ((sec7[byte_i] >> bit_i) & 1u);
                ++bit_pos;
            }
            raw[i] = static_cast<float>((ref_val + static_cast<double>(val) * b_fac) * d_inv);
        }
    }
    else if (tmpl == 2 || tmpl == 3)
    {
        // Complex packing (tmpl 2) and spatial differencing (tmpl 3)
        size_t sec5_off = 16;
        uint32_t ng = 0, ref_glen = 0, last_glen = 0;
        uint8_t miss_mgmt = 0, ref_gw = 0, nbits_gw = 0, len_inc = 0, nbits_glen = 0, order_sd = 0, octets_sd = 0;
        // Re-locate Section 5 for template 2/3 fields
        size_t sp = 16;
        while (sp + 5 <= len && std::memcmp(msg + sp, "7777", 4) != 0)
        {
            const uint32_t sl = u32(msg + sp);
            if (msg[sp + 4] == 5 && sl >= 47)
            {
                miss_mgmt = msg[sp + 22];
                ng = u32(msg + sp + 31);
                ref_gw = msg[sp + 35];
                nbits_gw = msg[sp + 36];
                ref_glen = u32(msg + sp + 37);
                len_inc = msg[sp + 41];
                last_glen = u32(msg + sp + 42);
                nbits_glen = msg[sp + 46];
                if (tmpl == 3 && sl >= 49)
                {
                    order_sd = msg[sp + 47];
                    octets_sd = msg[sp + 48];
                }
                break;
            }
            sp += sl;
        }
        (void)sec5_off;
        if (ng == 0)
            return false;

        size_t bit_pos = 0;
        auto read_u = [&](uint8_t bits) -> uint32_t {
            uint32_t v = 0;
            for (uint8_t b = 0; b < bits; ++b)
            {
                const size_t byte_i = bit_pos >> 3;
                const uint8_t bit_i = 7 - (bit_pos & 7);
                if (byte_i < sec7_len)
                    v = (v << 1) | ((sec7[byte_i] >> bit_i) & 1u);
                ++bit_pos;
            }
            return v;
        };
        auto read_sd_signed = [&](uint8_t octets) -> int64_t {
            const uint8_t bits = static_cast<uint8_t>(octets * 8);
            if (bits == 0)
                return 0;
            uint64_t v = 0;
            for (uint8_t b = 0; b < bits; ++b)
            {
                const size_t byte_i = bit_pos >> 3;
                const uint8_t bit_i = 7 - (bit_pos & 7);
                if (byte_i < sec7_len)
                    v = (v << 1) | ((sec7[byte_i] >> bit_i) & 1ULL);
                ++bit_pos;
            }
            const uint64_t sign_bit = 1ULL << (bits - 1);
            const int64_t mag = static_cast<int64_t>(v & (sign_bit - 1ULL));
            return (v & sign_bit) ? -mag : mag;
        };
        auto align_byte = [&]() { bit_pos = (bit_pos + 7) & ~size_t(7); };

        int64_t g1 = 0, g2 = 0, h_min = 0;
        if (tmpl == 3 && order_sd > 0 && octets_sd > 0)
        {
            g1 = read_sd_signed(octets_sd);
            if (order_sd == 2)
                g2 = read_sd_signed(octets_sd);
            h_min = read_sd_signed(octets_sd);
            align_byte();
        }

        std::vector<uint32_t> g_ref(ng), g_wid(ng), g_len(ng);
        for (uint32_t g = 0; g < ng; ++g)
            g_ref[g] = read_u(nbits);
        align_byte();
        for (uint32_t g = 0; g < ng; ++g)
            g_wid[g] = read_u(nbits_gw) + ref_gw;
        align_byte();
        for (uint32_t g = 0; g < ng; ++g)
            g_len[g] = read_u(nbits_glen) * len_inc + ref_glen;
        g_len[ng - 1] = last_glen;
        align_byte();

        std::vector<int64_t> ivals;
        ivals.reserve(n_data);
        for (uint32_t g = 0; g < ng; ++g)
        {
            const uint8_t w = static_cast<uint8_t>(g_wid[g]);
            const uint32_t miss_val = (w > 0 && w < 32) ? ((1u << w) - 1u) : 0xFFFFFFFFu;
            for (uint32_t k = 0; k < g_len[g]; ++k)
            {
                const uint32_t d = (w > 0) ? read_u(w) : 0;
                if (miss_mgmt > 0 && w > 0 && d == miss_val)
                    ivals.push_back(0);
                else
                    ivals.push_back(static_cast<int64_t>(g_ref[g]) + static_cast<int64_t>(d));
            }
        }
        if (ivals.size() < n_data)
            return false;

        if (tmpl == 3 && order_sd == 1 && n_data >= 1)
        {
            ivals[0] = g1;
            for (size_t i = 1; i < n_data; ++i)
                ivals[i] = ivals[i - 1] + (ivals[i] + h_min);
        }
        else if (tmpl == 3 && order_sd == 2 && n_data >= 2)
        {
            ivals[0] = g1;
            ivals[1] = g2;
            for (size_t i = 2; i < n_data; ++i)
                ivals[i] = (ivals[i] + h_min) + 2 * ivals[i - 1] - ivals[i - 2];
        }

        raw.resize(n_data);
        for (size_t i = 0; i < n_data; ++i)
            raw[i] = static_cast<float>((ref_val + static_cast<double>(ivals[i]) * b_fac) * d_inv);
    }
    else
    {
        return false;
    }

    grid_out.assign(kGridPts, 0.0f);
    const bool j_pos = (scan_mode & 0x40u) != 0 || la1_udeg < 0;
    const bool boust = (scan_mode & 0x10u) != 0;
    size_t di = 0;
    for (int j = 0; j < kLatN; ++j)
    {
        const int iy = j_pos ? j : (kLatN - 1 - j);
        const bool rev_x = boust && ((j & 1) != 0);
        for (int i = 0; i < kLonN; ++i)
        {
            const int ix = rev_x ? (kLonN - 1 - i) : i;
            const size_t grid_idx = static_cast<size_t>(j) * kLonN + static_cast<size_t>(i);
            bool present = true;
            if (bitmap)
            {
                const size_t bi = grid_idx >> 3;
                present = bi < bitmap_len && ((bitmap[bi] >> (7 - (grid_idx & 7))) & 1u) != 0;
            }
            if (present && di < raw.size())
                grid_out[static_cast<size_t>(iy) * kLonN + static_cast<size_t>(ix)] = raw[di++];
        }
    }
    return true;
}

// ---- WinHTTP S3 client

bool http_get_s3(HINTERNET hConnect, const std::wstring &path, const std::wstring &extra_headers, std::vector<uint8_t> &out)
{
    out.clear();
    HINTERNET hReq = WinHttpOpenRequest(hConnect, L"GET", path.c_str(), nullptr, WINHTTP_NO_REFERER,
                                        WINHTTP_DEFAULT_ACCEPT_TYPES, WINHTTP_FLAG_SECURE);
    if (!hReq)
        return false;
    if (!extra_headers.empty())
        WinHttpAddRequestHeaders(hReq, extra_headers.c_str(), static_cast<DWORD>(-1), WINHTTP_ADDREQ_FLAG_ADD);

    bool ok = false;
    if (WinHttpSendRequest(hReq, WINHTTP_NO_ADDITIONAL_HEADERS, 0, WINHTTP_NO_REQUEST_DATA, 0, 0, 0) &&
        WinHttpReceiveResponse(hReq, nullptr))
    {
        DWORD status = 0, slen = sizeof(status);
        WinHttpQueryHeaders(hReq, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, WINHTTP_HEADER_NAME_BY_INDEX,
                            &status, &slen, WINHTTP_NO_HEADER_INDEX);
        if (status == 200 || status == 206)
        {
            DWORD avail = 0;
            while (WinHttpQueryDataAvailable(hReq, &avail) && avail > 0)
            {
                const size_t old = out.size();
                out.resize(old + avail);
                DWORD read = 0;
                if (!WinHttpReadData(hReq, out.data() + old, avail, &read))
                    break;
                out.resize(old + read);
            }
            ok = !out.empty();
        }
    }
    WinHttpCloseHandle(hReq);
    return ok;
}

struct IdxEntry
{
    size_t start = 0;
    size_t end = 0;  // 0 = EOF
    std::string var;
    std::string level;
};

int64_t real_utc_seconds()
{
    FILETIME ft;
    GetSystemTimeAsFileTime(&ft);
    ULARGE_INTEGER uli;
    uli.LowPart = ft.dwLowDateTime;
    uli.HighPart = ft.dwHighDateTime;
    // Windows FILETIME (1601) -> Unix epoch (1970) in 100 ns ticks.
    return static_cast<int64_t>((uli.QuadPart - 116444736000000000ULL) / 10000000ULL);
}

int64_t current_target_utc_s()
{
    const int64_t real_s = real_utc_seconds();
    if (g_historical && g_sim_utc_s > 0)
        return std::clamp(g_sim_utc_s, real_s - 24LL * 3600LL, real_s);
    return real_s;
}

std::string gfs_path_for(int64_t cycle_utc_s, int fcst_hr, std::string &run_tag_out)
{
    const ULONGLONG ticks = static_cast<ULONGLONG>(cycle_utc_s) * 10000000ULL + 116444736000000000ULL;
    FILETIME ft{ static_cast<DWORD>(ticks & 0xFFFFFFFFULL), static_cast<DWORD>(ticks >> 32) };
    SYSTEMTIME st;
    FileTimeToSystemTime(&ft, &st);
    char date_buf[16], cyc_buf[8], fcst_buf[8];
    snprintf(date_buf, sizeof(date_buf), "%04d%02d%02d", st.wYear, st.wMonth, st.wDay);
    snprintf(cyc_buf, sizeof(cyc_buf), "%02d", st.wHour);
    snprintf(fcst_buf, sizeof(fcst_buf), "f%03d", fcst_hr);
    run_tag_out = std::string(date_buf) + " " + cyc_buf + "Z " + fcst_buf;
    return std::string("/gfs.") + date_buf + "/" + cyc_buf + "/atmos/gfs.t" + cyc_buf + "z.pgrb2.0p25." + fcst_buf;
}

bool download_gfs_snapshot(int64_t cycle_utc_s, int fcst_hr, GlobalData &out)
{
    HINTERNET hSession = WinHttpOpen(L"AtmosphereMod/0.8", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME,
                                     WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession)
        return false;
    WinHttpSetTimeouts(hSession, 8000, 8000, 8000, 20000);
    HINTERNET hConnect = WinHttpConnect(hSession, L"noaa-gfs-bdp-pds.s3.amazonaws.com", INTERNET_DEFAULT_HTTPS_PORT, 0);
    if (!hConnect)
    {
        WinHttpCloseHandle(hSession);
        return false;
    }

    std::string run_tag;
    const std::string p = gfs_path_for(cycle_utc_s, fcst_hr, run_tag);
    const std::wstring wp(p.begin(), p.end());
    std::vector<uint8_t> idx_bytes;
    if (!http_get_s3(hConnect, wp + L".idx", L"", idx_bytes))
    {
        WinHttpCloseHandle(hConnect);
        WinHttpCloseHandle(hSession);
        return false;
    }

    // Parse .idx
    std::vector<IdxEntry> entries;
    std::istringstream iss(std::string(idx_bytes.begin(), idx_bytes.end()));
    std::string line;
    while (std::getline(iss, line))
    {
        std::vector<std::string> parts;
        std::stringstream ls(line);
        std::string tok;
        while (std::getline(ls, tok, ':'))
            parts.push_back(tok);
        if (parts.size() < 5)
            continue;
        IdxEntry e;
        e.start = static_cast<size_t>(std::strtoull(parts[1].c_str(), nullptr, 10));
        e.var = parts[3];
        e.level = parts[4];
        if (!entries.empty())
            entries.back().end = e.start - 1;
        entries.push_back(std::move(e));
    }

    emit_log("noaa-gfs: downloading global 0.25 deg clouds/heights (" + run_tag + ") from AWS S3...");

    GlobalData next;
    next.cycle_utc_s = cycle_utc_s;
    next.fcst_hr = fcst_hr;
    next.run_tag = run_tag;
    next.tcdc_pct.assign(static_cast<size_t>(kLevels) * kGridPts, 0);
    next.hgt_m.assign(static_cast<size_t>(kLevels) * kGridPts, NAN);
    next.prate_mmh.assign(kGridPts, 0.0f);
    std::array<bool, kLevels> got_tcdc = {}, got_hgt = {};

    std::vector<uint8_t> msg;
    std::vector<float> grid;
    for (const IdxEntry &e : entries)
    {
        const bool is_tcdc = (e.var == "TCDC");
        const bool is_hgt = (e.var == "HGT");
        const bool is_prate = (e.var == "PRATE" && e.level == "surface");
        if (!is_tcdc && !is_hgt && !is_prate)
            continue;
        int lvl_idx = -1;
        if (!is_prate)
        {
            for (int j = 0; j < kLevels; ++j)
            {
                if (e.level == std::to_string(kLevelMb[j]) + " mb")
                {
                    lvl_idx = j;
                    break;
                }
            }
            if (lvl_idx < 0)
                continue;
        }
        if (e.end <= e.start)
            continue;

        wchar_t hdr[64];
        swprintf(hdr, 64, L"Range: bytes=%zu-%zu\r\n", e.start, e.end);
        if (!http_get_s3(hConnect, wp, hdr, msg))
            continue;
        if (!decode_grib2_message(msg.data(), msg.size(), grid))
            continue;

        if (is_prate)
        {
            for (size_t i = 0; i < kGridPts; ++i)
                next.prate_mmh[i] = std::max(0.0f, grid[i] * 3600.0f);  // kg/m^2/s -> mm/h
            next.has_prate = true;
            continue;
        }
        const size_t off = static_cast<size_t>(lvl_idx) * kGridPts;
        if (is_tcdc)
        {
            for (size_t i = 0; i < kGridPts; ++i)
                next.tcdc_pct[off + i] = static_cast<uint8_t>(std::clamp(std::lround(grid[i]), 0L, 100L));
            got_tcdc[lvl_idx] = true;
        }
        else
        {
            std::memcpy(next.hgt_m.data() + off, grid.data(), kGridPts * sizeof(float));
            got_hgt[lvl_idx] = true;
        }
    }

    WinHttpCloseHandle(hConnect);
    WinHttpCloseHandle(hSession);

    // Fill any intermediate levels that lacked HGT (e.g. 975, 950, 900 mb) by log-P interpolation.
    for (int j = 0; j < kLevels; ++j)
    {
        if (got_hgt[j])
            continue;
        int lo = j - 1, hi = j + 1;
        while (lo >= 0 && !got_hgt[lo])
            --lo;
        while (hi < kLevels && !got_hgt[hi])
            ++hi;
        if (lo >= 0 && hi < kLevels)
        {
            const double w = std::log(static_cast<double>(kLevelMb[j]) / kLevelMb[lo]) /
                             std::log(static_cast<double>(kLevelMb[hi]) / kLevelMb[lo]);
            const size_t o_lo = static_cast<size_t>(lo) * kGridPts;
            const size_t o_hi = static_cast<size_t>(hi) * kGridPts;
            const size_t o_dst = static_cast<size_t>(j) * kGridPts;
            for (size_t i = 0; i < kGridPts; ++i)
                next.hgt_m[o_dst + i] = static_cast<float>(next.hgt_m[o_lo + i] + w * (next.hgt_m[o_hi + i] - next.hgt_m[o_lo + i]));
            got_hgt[j] = true;
        }
    }

    int count_tcdc = 0;
    for (bool b : got_tcdc)
        if (b)
            ++count_tcdc;
    if (count_tcdc == 0)
    {
        emit_log("noaa-gfs: failed to decode any TCDC levels (" + run_tag + ")");
        return false;
    }

    next.ready = true;
    const bool got_prate = next.has_prate;
    out = std::move(next);
    emit_log("noaa-gfs: global 0.25 deg grid ready (" + std::to_string(count_tcdc) + "/" + std::to_string(kLevels) +
             " levels" + (got_prate ? ", +PRATE" : "") + ", " + run_tag + ")");
    return true;
}

// Find latest published GFS cycle <= target_utc_s (walking back 6h steps).
int64_t find_cycle_for(int64_t target_utc_s)
{
    HINTERNET hSession = WinHttpOpen(L"AtmosphereMod/0.8", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME,
                                     WINHTTP_NO_PROXY_BYPASS, 0);
    if (!hSession)
        return 0;
    WinHttpSetTimeouts(hSession, 5000, 5000, 5000, 10000);
    HINTERNET hConnect = WinHttpConnect(hSession, L"noaa-gfs-bdp-pds.s3.amazonaws.com", INTERNET_DEFAULT_HTTPS_PORT, 0);
    int64_t found = 0;
    if (hConnect)
    {
        const int64_t base_cycle = target_utc_s - (target_utc_s % 21600LL);
        std::vector<uint8_t> idx_bytes;
        std::string tag;
        for (int back = 0; back < 5; ++back)
        {
            const int64_t cand = base_cycle - static_cast<int64_t>(back) * 21600LL;
            const std::string p = gfs_path_for(cand, 1, tag);
            const std::wstring wp(p.begin(), p.end());
            if (http_get_s3(hConnect, wp + L".idx", L"", idx_bytes))
            {
                found = cand;
                break;
            }
        }
        WinHttpCloseHandle(hConnect);
    }
    WinHttpCloseHandle(hSession);
    return found;
}

void worker()
{
    int64_t cached_cycle = 0;
    for (;;)
    {
        int64_t target_s = 0;
        bool need_prev = false, need_next = false, need_prefetch = false;
        int want_lo = 0, want_hi = 1, want_pre = 2;
        int64_t cycle_s = 0;
        {
            std::unique_lock lock(g_mutex);
            g_cv.wait(lock, [] { return !g_running || g_active; });
            if (!g_running)
                break;
            target_s = current_target_utc_s();
            // Re-resolve cycle if none cached or target moved outside [cached_cycle, cached_cycle + 18h]
            if (cached_cycle == 0 || target_s < cached_cycle || target_s > cached_cycle + 18LL * 3600LL)
            {
                lock.unlock();
                const int64_t resolved = find_cycle_for(target_s);
                lock.lock();
                if (!g_running || !g_active)
                    continue;
                if (resolved == 0)
                {
                    emit_log("noaa-gfs: could not find a published GFS cycle on AWS S3");
                    g_cv.wait_for(lock, std::chrono::seconds(15));
                    continue;
                }
                cached_cycle = resolved;
                target_s = current_target_utc_s();
            }
            cycle_s = cached_cycle;
            const int64_t diff = std::max<int64_t>(0, target_s - cycle_s);
            want_lo = std::clamp(static_cast<int>(diff / 3600), 0, 119);
            want_hi = want_lo + 1;
            want_pre = want_hi + 1;
            const double alpha = static_cast<double>(diff - static_cast<int64_t>(want_lo) * 3600LL) / 3600.0;

            // Promote cached snapshots if time stepped forward by 1 hour.
            if (g_next.ready && g_next.cycle_utc_s == cycle_s && g_next.fcst_hr == want_lo)
            {
                g_prev = std::move(g_next);
                if (g_prefetch.ready && g_prefetch.cycle_utc_s == cycle_s && g_prefetch.fcst_hr == want_hi)
                    g_next = std::move(g_prefetch);
                else
                    g_next = GlobalData{};
            }

            need_prev = !(g_prev.ready && g_prev.cycle_utc_s == cycle_s && g_prev.fcst_hr == want_lo);
            need_next = !(g_next.ready && g_next.cycle_utc_s == cycle_s && g_next.fcst_hr == want_hi);
            need_prefetch = !need_prev && !need_next && alpha >= 0.80 && want_pre <= 120 &&
                            !(g_prefetch.ready && g_prefetch.cycle_utc_s == cycle_s && g_prefetch.fcst_hr == want_pre);

            auto recently_failed = [&](int hr) {
                return g_failed_cycle_utc_s == cycle_s && g_failed_fcst_hr == hr &&
                       GetTickCount64() - g_failed_tick < 30000ULL;
            };
            if (need_prev && recently_failed(want_lo))
                need_prev = false;
            if (need_next && recently_failed(want_hi))
                need_next = false;
            if (need_prefetch && recently_failed(want_pre))
                need_prefetch = false;

            if (!need_prev && !need_next && !need_prefetch)
            {
                g_cv.wait_for(lock, std::chrono::seconds(5));
                continue;
            }
        }

        const int dl_hr = need_prev ? want_lo : (need_next ? want_hi : want_pre);
        GlobalData snap;
        if (download_gfs_snapshot(cycle_s, dl_hr, snap))
        {
            const std::lock_guard lock(g_mutex);
            if (need_prev)
                g_prev = std::move(snap);
            else if (need_next)
                g_next = std::move(snap);
            else
                g_prefetch = std::move(snap);
        }
        else
        {
            const std::lock_guard lock(g_mutex);
            g_failed_cycle_utc_s = cycle_s;
            g_failed_fcst_hr = dl_hr;
            g_failed_tick = GetTickCount64();
        }
    }
}

double cover_pct_to_c(double pct)
{
    if (!(pct > 10.0))
        return 0.0;
    const double t = std::clamp(pct, 0.0, 100.0);
    // Calibrated to MSFS's weather-map C (cloud_anchor.h): FEW(20%)=0.21, SCT(45%)=0.38, BKN(75%)=0.58, OVC(100%)=1.0
    if (t <= 20.0)
        return 0.21 * ((t - 10.0) / 10.0);
    if (t <= 45.0)
        return 0.21 + (0.38 - 0.21) * ((t - 20.0) / 25.0);
    if (t <= 75.0)
        return 0.38 + (0.58 - 0.38) * ((t - 45.0) / 30.0);
    return 0.58 + (1.0 - 0.58) * ((t - 75.0) / 25.0);
}
} // namespace

void start(LogFn log_fn)
{
    const std::lock_guard lock(g_mutex);
    if (g_running)
        return;
    g_log = std::move(log_fn);
    g_running = true;
    g_thread = std::thread(worker);
}

void stop()
{
    {
        const std::lock_guard lock(g_mutex);
        if (!g_running)
            return;
        g_running = false;
    }
    g_cv.notify_all();
    if (g_thread.joinable())
        g_thread.join();
}

void set_active(bool active)
{
    bool wake = false;
    {
        const std::lock_guard lock(g_mutex);
        if (g_active != active)
        {
            g_active = active;
            if (active)
                wake = true;
        }
    }
    if (wake)
        g_cv.notify_one();
}

void set_params(float scatter, float cell_blend)
{
    const std::lock_guard lock(g_mutex);
    g_scatter = std::clamp(scatter, 0.0f, 1.0f);
    g_cell_blend = std::clamp(cell_blend, 0.0f, 1.0f);
}

void set_time(int64_t sim_utc_s, bool historical)
{
    bool wake = false;
    {
        const std::lock_guard lock(g_mutex);
        if (g_historical != historical || (historical && std::abs(sim_utc_s - g_sim_utc_s) > 60))
            wake = g_active;
        g_historical = historical;
        g_sim_utc_s = sim_utc_s;
    }
    if (wake)
        g_cv.notify_one();
}

bool fill_grid_table(double lat_deg, double lon_deg, uint8_t *out)
{
    std::memset(out, 0, kGridTableBytes);
    if (!std::isfinite(lat_deg) || !std::isfinite(lon_deg))
        return false;

    const std::lock_guard lock(g_mutex);
    if (!g_prev.ready)
        return false;

    const int64_t target_s = current_target_utc_s();
    const bool have_pair = g_next.ready && g_next.cycle_utc_s == g_prev.cycle_utc_s &&
                           g_next.fcst_hr == g_prev.fcst_hr + 1;
    const double alpha = have_pair
                             ? std::clamp(static_cast<double>(target_s - (g_prev.cycle_utc_s +
                                                                          static_cast<int64_t>(g_prev.fcst_hr) * 3600LL)) /
                                              3600.0,
                                          0.0, 1.0)
                             : 0.0;

    const int clat = std::clamp(static_cast<int>(std::lround(lat_deg / kStepDeg)), -360, 360);
    const int clon = static_cast<int>(std::lround(lon_deg / kStepDeg));

    const uint32_t header[4] = { kGridMagic, static_cast<uint32_t>(kGridN),
                                 static_cast<uint32_t>(kGridSlices), 0 };
    const float params0[4] = { static_cast<float>(clon), static_cast<float>(clat), static_cast<float>(kHalfGrid),
                               static_cast<float>(1.0 / kStepDeg) };
    const float params1[4] = { g_scatter, g_cell_blend, static_cast<float>(kLonN), 0.0f };
    const float params2[4] = { 0.0f, 0.0f, 0.0f, 0.0f };

    std::memcpy(out + 0, header, sizeof(header));
    std::memcpy(out + 16, params0, sizeof(params0));
    std::memcpy(out + 32, params1, sizeof(params1));
    std::memcpy(out + 48, params2, sizeof(params2));

    for (int gy = 0; gy < kGridN; ++gy)
    {
        const int lat_i = clat + (gy - kHalfGrid);
        const int iy = std::clamp(lat_i + 360, 0, kLatN - 1);  // 0 = -90, 720 = +90
        for (int gx = 0; gx < kGridN; ++gx)
        {
            int ix = (clon + (gx - kHalfGrid)) % kLonN;
            if (ix < 0)
                ix += kLonN;
            const size_t pt = static_cast<size_t>(iy) * kLonN + static_cast<size_t>(ix);

            auto sample_tcdc = [&](int l) -> double {
                const size_t idx = static_cast<size_t>(l) * kGridPts + pt;
                const double a = static_cast<double>(g_prev.tcdc_pct[idx]);
                if (!have_pair)
                    return a;
                const double b = static_cast<double>(g_next.tcdc_pct[idx]);
                return a + alpha * (b - a);
            };
            auto sample_hgt = [&](int l) -> float {
                const size_t idx = static_cast<size_t>(l) * kGridPts + pt;
                const float a = g_prev.hgt_m[idx];
                if (!have_pair || !std::isfinite(a))
                    return a;
                const float b = g_next.hgt_m[idx];
                return std::isfinite(b) ? static_cast<float>(a + alpha * (b - a)) : a;
            };

            std::vector<anchor::Layer> layers;
            layers.reserve(kLevels);
            for (int l = 0; l < kLevels; ++l)
            {
                const double c = cover_pct_to_c(sample_tcdc(l));
                const float h_cur = sample_hgt(l);
                if (!(c > 0.0) || !std::isfinite(h_cur))
                    continue;
                const float h_prev = (l > 0) ? sample_hgt(l - 1) : NAN;
                const float h_next = (l + 1 < kLevels) ? sample_hgt(l + 1) : NAN;
                const double lo = std::isfinite(h_prev) ? 0.5 * (h_prev + h_cur) : std::max(0.0, h_cur - 250.0);
                const double hi = std::isfinite(h_next) ? 0.5 * (h_cur + h_next) : (h_cur + 800.0);
                if (hi <= lo)
                    continue;
                anchor::Layer lay;
                lay.base_m = static_cast<float>(std::max(0.0, lo));
                lay.top_m = static_cast<float>(hi);
                lay.value = static_cast<float>(c);
                lay.kind = anchor::kSmoothDeck;
                layers.push_back(lay);
            }

            const size_t cell_idx = static_cast<size_t>(gy) * kGridN + static_cast<size_t>(gx);
            float *dst = reinterpret_cast<float *>(out + 64 + cell_idx * kGridCellFloats * sizeof(float));
            for (int k = 0; k < kGridSlices; ++k)
            {
                float best = 0.0f;
                for (const anchor::Layer &lay : layers)
                {
                    if (anchor::slice_in(lay, k))
                        best = std::max(best, lay.value);
                }
                dst[k] = best;
            }
            float prate = 0.0f;
            if (g_prev.has_prate && have_pair && g_next.has_prate)
            {
                const float a = g_prev.prate_mmh[pt];
                const float b = g_next.prate_mmh[pt];
                prate = static_cast<float>(a + alpha * (b - a));
            }
            else if (have_pair && g_next.has_prate)
            {
                prate = g_next.prate_mmh[pt];
            }
            else if (g_prev.has_prate)
            {
                prate = g_prev.prate_mmh[pt];
            }
            dst[kGridSlices] = prate;
        }
    }
    return true;
}
} // namespace noaa_gfs
