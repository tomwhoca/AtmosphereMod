// The airport glow along the views, on a lattice (ground lighting; tools/patch_dxil.py GLOW_LAT_*, where the layout
// and the reasons are; notes/ground-lighting.md). The add-on dispatches this right after ch_volumetric_clouds_render,
// on its root signature: 20 x 12 groups of 8 x 8, a thread per node. A node is a fog profile cell's centre on the
// screen (160 x 90) and a depth along its view; per node the light the airport's lights and lamps put into the fog
// between the camera and that depth, scattered toward the camera, and the fog's share lost up to there. Also, with
// or without a map, each profile cell resolved for the merge's aircraft lights (RES_*). The clouds'
// merge reads the nodes around its pixel at the pixel's own depth instead of walking its view through the map
// (16 Dec: 13 passes a pixel at full resolution, the largest part of the merge's time).
// Our own shader (it replaces nothing). Every address it reads or writes is inside its regions by construction: the
// indices are clamped (the sim binds the buffer as a root UAV, which isn't bounds-checked).

#ifndef SPACE
#define SPACE space50  // the mod's register space (the installer's --renodx: space51)
#endif

// the glow map (patch_dxil.py GLOW_*, addon/src/glow_map.h)
#define GLOW_REGION 0x2000000
#define GLOW_MAGIC 0x574F4C47u
#define GLOW_HEADER 64
#define GLOW_N 256
#define GLOW_SLICES 7
#define GLOW_CELL_M 15.625
#define GLOW_HEIGHT0 2.0
#define GLOW_HEIGHT_BASE_LOG2 1.2016338611696504  // log2(2.3)
#define GLOW_TOP_M 294.0717779999999  // GLOW_HEIGHT0 (2.3^6 - 1): the top slice's height
#define GLOW_PACK_BIAS 15
#define GLOW_EDGE_CELLS 8.0
#define GLOW_FRESH_FRAMES 64
#define LIGHT_ANCHOR 0x1800020  // LIGHT_POINT_REGION + 32
// the fog profile (FOG_PROFILE_*)
#define PROFILE_REGION 0xF00000
#define PROFILE_NX 160
#define PROFILE_NY 90
#define PROFILE_CELL 32
#define PROFILE_FRESH_FRAMES 12
#define PROFILE_SEES_SLOPE 0.013888888888888888  // 1 / ((SEES[1] - SEES[0]) D[3]) = 1 / (0.4 * 180)
#define PROFILE_SEES_0 -1.25                     // -SEES[0] / (SEES[1] - SEES[0])
#define PROFILE_SHORT 0.02
// the profile's cells resolved for the merge (FOG_RES_*): a header of 16 bytes (word 0: RES_MAGIC16 << 16 | the frame),
// then 16 bytes a cell: the optical depths at the first three depths, then the fourth's and the surface's distance's
// codes (16 bits each: a logarithm over the range, RES_*_LOG2 its low end and RES_*_SPAN its octaves)
#define RES_REGION 0x32C4440
#define RES_HEADER 16
#define RES_MAGIC16 0x5052u
#define RES_TAU_LOG2 -24.0
#define RES_TAU_SPAN 30.0
#define RES_SURF_LOG2 -7.0
#define RES_SURF_SPAN 24.0
// the lattice (GLOW_LAT_*)
#define LAT_REGION 0x2800000
#define LAT_HEADER 64
#define LAT_MAGIC16 0x4C56u
#define LAT_K 49          // depths a node, the camera's (0) included
#define LAT_END_M 250.0   // LAMP_S_END: the merge's views end there
#define LAT_K1 20.0       // the depths' coordinate: this many steps by distance, as log(1 + s / LAT_S0) ...
#define LAT_S0 2.0
#define LAT_Q1 4.135408229874441  // LAT_K1 / ln(1 + LAT_END_M / LAT_S0)
#define LAT_BETA 3.0      // ... and this many per slice of the map the view rises or sinks through
#define LAT_BELOW_M 30.0  // ... down to this far below the lights' plane
#define LAT_SUB 2         // the map's points a step
#define LAT_SOLVE 8       // the passes that find a step's end
#define INV_4PI 0.07957747154594767

static const float PROFILE_D[4] = { 6.0, 20.0, 60.0, 180.0 };

cbuffer ModParams : register(b0, SPACE)
{
    uint g_flags;  // DebugCapture: the frame in 16-31
    uint g_capture;
    float2 g_extra;
    float4 g_tunables[3];
};
// (MSFS's Global constants, the cloud renderer's cb1: [134]-[136] the view's rows, [170].x and [171].y the
// projection's scales: the merge's own ray)
cbuffer GlobalConstant : register(b1, space0)
{
    float4 g_global[300];
};
RWByteAddressBuffer g_buffer : register(u0, SPACE);

// The map's frame, for all of a thread's points.
struct Frame
{
    float3 plane;  // the lights' plane: y = plane.x + plane.y x + plane.z z
    float3 off;    // from a camera-relative place to the map's frame
};

// The map's light at p (camera-relative): patch_dxil.py glow_point, without its weight.
float3 glow_point(float3 p, Frame fr)
{
    const float3 q = p + fr.off;
    const float2 f = float2(q.x, q.z) * (1.0 / GLOW_CELL_M) + (GLOW_N / 2 - 0.5);
    const float edge = saturate(min(min(f.x, GLOW_N - 1.0 - f.x), min(f.y, GLOW_N - 1.0 - f.y)) * (1.0 / GLOW_EDGE_CELLS));
    const float2 cl = clamp(f, 0.0, GLOW_N - 1.0);
    const uint2 ic = min(uint2(cl), uint2(GLOW_N - 1, GLOW_N - 1));
    const float2 t = cl - float2(ic);
    const float hp = max(q.y - (fr.plane.x + fr.plane.y * q.x + fr.plane.z * q.z), 0.0);
    const float uc = min(log2(hp * (1.0 / GLOW_HEIGHT0) + 1.0) * (1.0 / GLOW_HEIGHT_BASE_LOG2), GLOW_SLICES - 1.0);
    const uint k = min(uint(uc), uint(GLOW_SLICES - 2));
    const float fk = uc - float(k);
    const float over = GLOW_TOP_M / max(hp, GLOW_TOP_M);
    const uint addr = (((k * GLOW_N + ic.x) * GLOW_N + ic.y) << 4) + (GLOW_REGION + GLOW_HEADER);
    const float bil[4] = { (1.0 - t.x) * (1.0 - t.y), t.x * (1.0 - t.y), (1.0 - t.x) * t.y, t.x * t.y };
    float3 sum = 0.0;
    for (uint s = 0; s < 2; ++s)
    {
        const uint4 quad = g_buffer.Load4(addr + s * (16 * GLOW_N * GLOW_N));
        const float ws = s == 0 ? 1.0 - fk : fk;
        for (uint c = 0; c < 4; ++c)
        {
            const uint w = quad[c];
            const float scale = asfloat(((w >> 27) + (127 - GLOW_PACK_BIAS)) << 23);
            sum += float3(float(w & 511u), float((w >> 9) & 511u), float((w >> 18) & 511u)) * (bil[c] * ws * scale);
        }
    }
    return sum * (edge * over * over);
}

// A profile cell's optical depths at PROFILE_D and its weight (emit_profile_taus: a depth beyond the cell's surface
// the fog before it carried on; a cell that doesn't see far counts little; one not recorded lately is clear).
void profile_cell(uint cx, uint cy, uint frame, out float4 vals, out float weight, out float surface)
{
    const uint a = (cy * PROFILE_NX + cx) * PROFILE_CELL + PROFILE_REGION;
    const float4 r0 = asfloat(g_buffer.Load4(a));
    const uint4 r1 = g_buffer.Load4(a + 16);
    const bool ok = (r1.x & 65536u) != 0 && ((frame - (r1.x & 65535u)) & 65535u) <= PROFILE_FRESH_FRAMES;
    const float tsurf = asfloat(r1.y), sig_s = max(asfloat(r1.z), 0.0), tau_s = max(asfloat(r1.w), 0.0);
    float run = 0.0;
    for (uint k = 0; k < 4; ++k)
    {
        run = max(max(r0[k], 0.0), run);
        const float carried = max(sig_s * (PROFILE_D[k] - tsurf) + tau_s, run);
        vals[k] = ok ? (PROFILE_D[k] <= tsurf ? run : carried) : 0.0;
    }
    weight = ok ? saturate(tsurf * PROFILE_SEES_SLOPE + PROFILE_SEES_0) * (1.0 - PROFILE_SHORT) + PROFILE_SHORT : 1.0;
    surface = ok ? tsurf : 1e30;  // (a cell that's clear counts fully for every pixel)
}

// A value's 16 bit code: its logarithm over [2^low, 2^(low + span)] (the merge's emit_profile_resolved decodes it).
uint code16(float x, float low, float span)
{
    return uint(saturate((log2(max(x, 1e-30)) - low) * (1.0 / span)) * 65535.0 + 0.5);
}

// The optical depth at s, linear between the profile's depths (the last slope beyond): the merge's fog_linear.
float tau_at(float4 taus, float s)
{
    float sig = taus.x * (1.0 / 6.0), tb = 0.0, kb = 0.0;
    if (s >= 6.0) { sig = (taus.y - taus.x) * (1.0 / 14.0); tb = taus.x; kb = 6.0; }
    if (s >= 20.0) { sig = (taus.z - taus.y) * (1.0 / 40.0); tb = taus.y; kb = 20.0; }
    if (s >= 60.0) { sig = (taus.w - taus.z) * (1.0 / 120.0); tb = taus.z; kb = 60.0; }
    return max(sig * (s - kb) + tb, 0.0);
}

// Where the optical depth reaches target: the merge's fog_inverse.
float tau_inverse(float4 taus, float target)
{
    float sig = taus.x * (1.0 / 6.0), tb = 0.0, kb = 0.0;
    if (target >= taus.x) { sig = (taus.y - taus.x) * (1.0 / 14.0); tb = taus.x; kb = 6.0; }
    if (target >= taus.y) { sig = (taus.z - taus.y) * (1.0 / 40.0); tb = taus.y; kb = 20.0; }
    if (target >= taus.z) { sig = (taus.w - taus.z) * (1.0 / 120.0); tb = taus.z; kb = 60.0; }
    return (target - tb) / max(sig, 1e-6) + kb;
}

// A height above the lights' plane in the map's slices (below it mirrored, to LAT_BELOW_M).
float slices_of(float h)
{
    const float x = max(h, -LAT_BELOW_M);
    return (x < 0.0 ? -1.0 : 1.0) * log2(abs(x) * (1.0 / GLOW_HEIGHT0) + 1.0) * (1.0 / GLOW_HEIGHT_BASE_LOG2);
}

// The depths' coordinate at distance s along a view (0 at the camera; a node at each whole number): by the
// distance and by the map's slices passed. eye_h: the camera above the plane, rise: the view's climb per metre,
// eye_k: slices_of(eye_h). The merge's (patch_dxil.py glow_lattice_q).
float depth_q(float s, float eye_h, float rise, float eye_k)
{
    return LAT_Q1 * log(1.0 + s * (1.0 / LAT_S0)) + LAT_BETA * abs(slices_of(eye_h + s * rise) - eye_k);
}

float depth_q_slope(float s, float eye_h, float rise)
{
    const float h = eye_h + s * rise;
    const float below = h < -LAT_BELOW_M ? 0.0 : 1.0;
    return LAT_Q1 / (LAT_S0 + s) +
           below * LAT_BETA * abs(rise) / ((GLOW_HEIGHT0 + abs(h)) * (GLOW_HEIGHT_BASE_LOG2 * 0.6931471805599453));
}

[numthreads(8, 8, 1)]
void main(uint3 id : SV_DispatchThreadID)
{
    if (id.x >= PROFILE_NX || id.y >= PROFILE_NY)
        return;
    const uint frame = (g_flags >> 16) & 65535u;
    // the fog profile's cell, resolved once for the merge's pixels around it (the aircraft lights' fog)
    {
        float4 vals;
        float weight, surface;
        profile_cell(id.x, id.y, frame, vals, weight, surface);
        g_buffer.Store4(RES_REGION + RES_HEADER + (id.y * PROFILE_NX + id.x) * 16,
                        uint4(asuint(vals.x), asuint(vals.y), asuint(vals.z),
                              code16(vals.w, RES_TAU_LOG2, RES_TAU_SPAN) |
                              (code16(surface, RES_SURF_LOG2, RES_SURF_SPAN) << 16)));
        if (id.x == 0 && id.y == 0)
            g_buffer.Store4(RES_REGION, uint4((RES_MAGIC16 << 16) | frame, 0, 0, 0));
    }
    // the map: uploaded, its anchor's place fresh and of this map (the merge's own checks)
    const uint4 gh = g_buffer.Load4(GLOW_REGION);
    const uint4 ga = g_buffer.Load4(LIGHT_ANCHOR);
    const float4 pr = asfloat(g_buffer.Load4(GLOW_REGION + 32)), ar = asfloat(g_buffer.Load4(GLOW_REGION + 48));
    const float strength = max(asfloat(gh.z), 0.0);
    const uint mark = ga.w >> 16, serial = gh.y & 65535u, was = gh.y >> 16;
    const bool is_new = mark == serial;
    const bool valid = gh.x == GLOW_MAGIC && (is_new || (mark == was && was != 0)) &&
                       ((frame - ga.w) & 65535u) <= GLOW_FRESH_FRAMES && strength > 0.0;
    Frame fr;
    fr.plane = pr.xyz;
    fr.off = (is_new ? ar.xyz : float3(asfloat(gh.w), pr.w, ar.w)) - asfloat(ga.xyz);
    const float eye_h = fr.off.y - (fr.plane.x + fr.plane.y * fr.off.x + fr.plane.z * fr.off.z);
    const bool finite = eye_h == eye_h && abs(eye_h) < 1e9;
    if (id.x == 0 && id.y == 0)
        g_buffer.Store4(LAT_REGION, valid && finite
            ? uint4((LAT_MAGIC16 << 16) | frame, asuint(eye_h), asuint(fr.plane.y), asuint(fr.plane.z))
            : uint4(0, 0, 0, 0));
    if (!(valid && finite))
        return;

    // the node's view: the merge's ray at the cell's centre
    const float2 uv = (float2(id.xy) + 0.5) * float2(1.0 / PROFILE_NX, 1.0 / PROFILE_NY);
    const float ax = (uv.x * 2.0 - 1.0) / g_global[170].x, ay = (uv.y * -2.0 + 1.0) / g_global[171].y;
    const float3 du = g_global[134].xyz * ax + g_global[135].xyz * ay + g_global[136].xyz;
    const float3 d = du / max(length(du), 1e-12);
    const float rise = d.y - (fr.plane.y * d.x + fr.plane.z * d.z);
    const float eye_k = slices_of(eye_h);

    // its fog: the profile at the cell's centre as the merge reads it there (a cubic B-spline: 1/6, 2/3, 1/6 each
    // way), for a view to the profile's last depth
    float4 num = 0.0;
    float den = 0.0;
    for (int oy = -1; oy <= 1; ++oy)
        for (int ox = -1; ox <= 1; ++ox)
        {
            const uint cx = uint(clamp(int(id.x) + ox, 0, PROFILE_NX - 1)), cy = uint(clamp(int(id.y) + oy, 0, PROFILE_NY - 1));
            float4 vals;
            float weight, surface;
            profile_cell(cx, cy, frame, vals, weight, surface);
            const float w = (ox == 0 ? 2.0 / 3.0 : 1.0 / 6.0) * (oy == 0 ? 2.0 / 3.0 : 1.0 / 6.0) * weight;
            num += vals * w;
            den += w;
        }
    float4 taus = num / max(den, 1e-6);
    taus.y = max(taus.y, taus.x);
    taus.z = max(taus.z, taus.y);
    taus.w = max(taus.w, taus.z);

    const uint base = LAT_REGION + LAT_HEADER + (id.y * PROFILE_NX + id.x) * (LAT_K * 16);
    g_buffer.Store4(base, uint4(0, 0, 0, 0));
    const float q_end = depth_q(LAT_END_M, eye_h, rise, eye_k);
    const float scale = strength * INV_4PI;
    float3 sum = 0.0;
    float s_a = 0.0, u_a = 0.0;
    for (uint k = 1; k < LAT_K; ++k)
    {
        // the step's end: where the coordinate reaches k (it only grows along the view: Newton's step where it
        // stays between the bounds, else their middle)
        float s_b = LAT_END_M;
        if (q_end > float(k))
        {
            float lo = s_a, hi = LAT_END_M;
            s_b = min(s_a + 1.0 / max(depth_q_slope(s_a, eye_h, rise), 1e-6), 0.5 * (lo + hi));
            for (uint n = 0; n < LAT_SOLVE; ++n)
            {
                const float f = depth_q(s_b, eye_h, rise, eye_k) - float(k);
                if (f < 0.0)
                    lo = s_b;
                else
                    hi = s_b;
                const float next = s_b - f / max(depth_q_slope(s_b, eye_h, rise), 1e-6);
                // (>=, <=: a pass that has arrived stays; thrown to the middle, the step ended tens of metres out)
                s_b = next >= lo && next <= hi ? next : 0.5 * (lo + hi);
            }
        }
        const float u_b = max(1.0 - exp(-tau_at(taus, s_b)), u_a);
        const float du_ = u_b - u_a;
        if (du_ > 1e-7)
        {
            float3 light = 0.0;
            for (uint i = 0; i < LAT_SUB; ++i)
            {
                // (its points at the middles of equal shares of the light the fog scatters in the step)
                const float u = u_a + du_ * ((float(i) + 0.5) / LAT_SUB);
                const float s = clamp(tau_inverse(taus, -log(max(1.0 - u, 1e-30))), s_a, s_b);
                light += glow_point(d * s, fr);
            }
            sum += light * (du_ * scale / LAT_SUB);
        }
        g_buffer.Store4(base + k * 16, uint4(asuint(sum.x), asuint(sum.y), asuint(sum.z), asuint(u_b)));
        s_a = s_b;
        u_a = u_b;
    }
}
