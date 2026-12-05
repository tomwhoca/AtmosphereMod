// The aircraft lights' lamps, prepared for the clouds' merge (tools/patch_dxil.py LAMP_*, where the layouts and the
// reasons are). The add-on dispatches this right after ch_deferred_shadows, on its root signature, with MSFS's
// ray-tracing scene (its TLAS, Raytraced Shadows) bound there: one group per lamp the merge will light the fog with.
// From the candidates cs_ApplyLights copied (the previous frame's: every light the mod stands in for), each group:
//   - continues the lamps of the frame before (CACHE_*): MSFS's list holds only the lights whose bounding sphere is
//     in the view, so a lamp gone from it with its sphere out of the view is kept, re-found on its mount;
//   - ranks them by importance and takes the one of its rank (the LAMP_MAX most important; each fading in and out
//     of the selection);
//   - finds the part of the scene it sits on and takes its frame (FRAME_*: the part's own axes in the world, from
//     the TLAS's object-to-world matrix; it turns and banks with the aircraft);
//   - traces the airframe about it: the distance from the lamp to the first surface in each direction of an
//     octahedral map (a cone's zoomed onto its beam; a point light's the sphere), each texel pre-filtered (soft: the
//     blocked texels' weight about it, their nearest and farthest distance); how far a spot's axis runs free, how
//     much of a point light gets out past the airframe;
//   - writes its record. Group 0 also the header: the fog at the camera, the texture's offset (the cloud's wisps,
//     fixed in the air: moved by the camera's own motion every frame).
// Once, all groups: the texture's volume. Our own shader (it replaces nothing): every aircraft, nothing per model.

#ifndef SPACE
#define SPACE space50  // the mod's register space (the installer's --renodx: space51)
#endif

#define RAW_REGION 0x1241000
#define RAW_HEADER 32
#define RAW_RECORD 64
#define RAW_MAX 192
#define LAMP_REGION 0x1260000
#define LAMP_HEADER 64
#define LAMP_RECORD 80
#define LAMP_MAX 32
#define LAMP_FRESH_FRAMES 12  // (presents: frame generation presents 2 to 4 frames a rendered one)
#define LAMP_STAMP_BIT 0x80000u  // (the lamps' table's stamp: this layout)
#define IMPORTANCE_M 10.0
#define RANK_FADE 0.5
#define GLOW_FACTOR 0.0015831434944115277  // LAMP_GLOW / (LAMP_GLOW_SAMPLES 16 pi^2)
#define GLOW_CUT 0.005  // a glow under this part of the strongest lamp's power: none
#define SHADOW_REGION 0x1261000
#define SHADOW_MAPS (SHADOW_REGION + 256)
#define SHADOW_N 48
#define SHADOW_MAP_BYTES (SHADOW_N * SHADOW_N * 4)
#define SHADOW_START_M 0.35
#define SHADOW_RAY_M 80.0
#define SHADOW_SAME_M 0.01
#define SHADOW_SAME_BEAM 0.999999  // (lamps at one place share a map with the same beam and zoom)
#define SHADOW_ERODE 1  // each texel blocked if any within this many texels is (closes slits)
#define SHADOW_CUT 0.3684031498640387  // a cone at 5 % of its most: sat(cos z + w) = 0.05^(1/3)
#define SHADOW_COVER 1.25              // a cone's map: to this times the angle where it falls to 5 %
#define SHADOW_MIN_RAD 0.06981317007977318  // ... at least 4 deg
#define SHADOW_FULL_RAD 1.5707963267948966  // ... to 90 deg or more: the whole sphere
#define SHADOW_TAPS 4                  // the penumbra: SHADOW_W over this many texels each way
#define SHADOW_PER_OCT 522.55462739087 // distances in codes: 4095 of log distance from SHADOW_START_M to SHADOW_RAY_M
#define SHADOW_NONE 0xFFFFu
#define SHADOW_THREADS 576
#define FRAME_REGION (LAMP_REGION + LAMP_HEADER + LAMP_MAX * LAMP_RECORD)  // per lamp: its map's frame
#define FRAME_BYTES 32
#define FRAME_MOUNT_M 5.0    // the part a lamp sits on: its mount, behind it along its axis, at most this far
#define FRAME_RAY_M 20.0     // ... else the nearest part within this
#define FRAME_DIRS 14        // ... in these directions: the cube's faces and corners
#define FRAME_WORLD 1e-6     // a part's axes within this of the world's own: not a part that turns, passed over
#define FRAME_DIAG 0.5773502691896258
#define AXIS_PROBES 5        // a spot's axis and four directions a map texel about it
#define AXIS_PROBE_TAN 0.0655  // tan 3.75 deg
#define FOG_REGION 0x3E3000
#define FOG_POINTS 4
#define FOG_POINT_BYTES 32
#define FOG_FRESH_FRAMES 12
#define FOG_COCKPIT_M 3.0
#define TEX_REGION 0xF80000
#define TEX_N 32
#define TEX_TEXEL_M 0.5
#define TEX_MAGIC 0x31584554u  // 'TEX1'
#define TEX_PENDING 0x50000000u  // (| the frame: the volume written in that frame's dispatch)
#define TEX_MAX 2.0          // the texture's strength at most (C44)
#define TEX_STREAK 2.0       // texels a frame the texture passes at most: faster, it stretches along the camera's way
#define TEX_STREAK_BLEND 0.1 // ... eased in by this a frame
#define TEX_STILL_M 1e-4     // (a move under this in a frame: paused, the streaks stay)
#define TEX_CUT_M 150.0      // a longer move in one frame is a camera cut
#define TEX_GAIN 2.4
#define CACHE_REGION 0x1600000  // the lamps of a run, kept for the next (two: by turns, CACHE_HALF_MAGIC)
#define CACHE_HALF_MAGIC 0x43000000u  // LAMP_REGION + 36: | the half the last run wrote << 16 | its frame
#define CACHE_BYTES 144
#ifndef CACHE_STEADY
#define CACHE_STEADY 30      // frames a lamp was in the list at least, to be kept when it leaves it (not a flash)
#endif
#ifndef CACHE_KEEP
#define CACHE_KEEP 1800      // frames at most a lamp is kept out of the list
#endif
#define CACHE_MATCH_M 1.0    // a candidate continues a lamp within this of where it's foreseen ...
#define CACHE_MATCH_PART 0.02  // ... and this part of its distance
#define CACHE_EDGE 0.02      // out of the view: the sphere past a side by more than its radius less this part of it
#define CACHE_COS_MIN 0.008726535498373935  // (MSFS's spheres: a cone's angle at most 89.5 deg)
#define FIELD_BIT 4096u      // compute DebugCapture bit 12: the 24 MB buffer (the cache's room)
#define LAMPS_ON_BIT 1024u   // compute DebugCapture bit 10: the mod's own aircraft lights
#define BUFFER_BIT 128u      // bit 7: the debug buffer is 20 MB
#define TLAS_BIT 32u         // bit 5: MSFS's TLAS is bound
#define RAY_INSTANCE_MASK 1  // (the aircraft's shadow on clouds traces with it)

// the texture's axes in the world's (a fixed turn: no flight direction runs along the lattice)
static const float3 TEX_ROT0 = float3(0.703061, -0.678074, 0.214289);
static const float3 TEX_ROT1 = float3(0.527295, 0.294895, -0.796867);
static const float3 TEX_ROT2 = float3(0.477142, 0.673240, 0.564875);

cbuffer ModParams : register(b0, SPACE)
{
    uint g_flags;  // DebugCapture: the bits above, the frame in 16-31
    uint g_capture;
    float2 g_extra;
    float4 g_tunables[3];
};
// (MSFS's Global constants, ch_deferred_shadows' cb0: [132] the camera in the lights' frame, [133] the camera a frame
// ago)
cbuffer GlobalConstant : register(b0, space0)
{
    float4 g_global[300];
};
RWByteAddressBuffer g_buffer : register(u0, SPACE);
RaytracingAccelerationStructure g_scene : register(t0, SPACE);

groupshared uint s_ta[SHADOW_N * SHADOW_N];   // the map's passes: the rays' codes, the lows and highs across
groupshared uint s_tb[SHADOW_N * SHADOW_N];   // ... eroded
groupshared float s_tf[SHADOW_N * SHADOW_N];  // ... the blocked texels' weight across
groupshared float s_importance[RAW_MAX + LAMP_MAX];  // (the copy's candidates, then the lamps kept)
groupshared uint s_rank[RAW_MAX + LAMP_MAX];
groupshared float4 s_keep[LAMP_MAX][4];  // the frame before's lamps, as kept now (rows)
groupshared uint s_kept[LAMP_MAX];       // ... 1 kept
groupshared uint s_matched[LAMP_MAX];    // ... the candidate that continues it (0xFFFFFFFF: none)
groupshared uint s_slots[LAMP_MAX];  // the candidate of each rank
groupshared float s_probe[AXIS_PROBES + FRAME_DIRS];
groupshared float4 s_row[4];         // this group's candidate
groupshared uint s_mine;             // its index (0xFFFFFFFF: none)
groupshared uint s_map;              // the slot whose map it uses
groupshared float s_cut;             // the first candidate left out's importance (0: none)
groupshared float s_strongest;       // the lamps' largest power
groupshared float3 s_frame[3];       // the map's frame: its axes in the world's (the third its beam)
groupshared float s_zoom;            // the map's zoom: the part [-s, s]^2 of the octahedral square it covers (1: all)

// the penumbra's weights (a Gaussian of 1.6 texels; patch_dxil.py LAMP_SHADOW_WEIGHTS), the middle first
static const float SHADOW_W[SHADOW_TAPS + 1] = {
    0.2504044771194458, 0.20597709715366364, 0.11464352160692215, 0.043175145983695984, 0.011002004146575928
};

static const float3 FRAME_DIR[FRAME_DIRS] = {
    float3(1, 0, 0), float3(-1, 0, 0), float3(0, 1, 0), float3(0, -1, 0), float3(0, 0, 1), float3(0, 0, -1),
    float3(FRAME_DIAG, FRAME_DIAG, FRAME_DIAG), float3(-FRAME_DIAG, FRAME_DIAG, FRAME_DIAG),
    float3(FRAME_DIAG, -FRAME_DIAG, FRAME_DIAG), float3(-FRAME_DIAG, -FRAME_DIAG, FRAME_DIAG),
    float3(FRAME_DIAG, FRAME_DIAG, -FRAME_DIAG), float3(-FRAME_DIAG, FRAME_DIAG, -FRAME_DIAG),
    float3(FRAME_DIAG, -FRAME_DIAG, -FRAME_DIAG), float3(-FRAME_DIAG, -FRAME_DIAG, -FRAME_DIAG)
};

// A lamp's map's zoom: the part [-s, s]^2 of the octahedral square it covers, its beam on the middle. A cone's to
// SHADOW_COVER times where it falls to 5 % of its most (at least SHADOW_MIN_RAD): the square's half-width at that
// angle, sin / (sin + cos); a point light's, a disk's, a cone's to SHADOW_FULL_RAD or more: 1, the sphere.
float map_zoom(float z, float w, bool disk)
{
    if (!(z > 1e-3) || disk)
        return 1.0;
    const float th = max(acos(clamp((SHADOW_CUT - w) / z, -1.0, 1.0)) * SHADOW_COVER, SHADOW_MIN_RAD);
    return th >= SHADOW_FULL_RAD ? 1.0 : sin(th) / (sin(th) + cos(th));
}

// The octahedral square [-1, 1]^2 to a direction (the lower hemisphere folded out to the corners).
float3 oct_decode(float2 p)
{
    float3 n = float3(p, 1.0 - abs(p.x) - abs(p.y));
    if (n.z < 0.0)
        n.xy = (1.0 - abs(n.yx)) * float2(n.x >= 0.0 ? 1.0 : -1.0, n.y >= 0.0 ? 1.0 : -1.0);
    return normalize(n);
}

// A texel's index, one outside the map (up to a map's width) read across its edge: as the octahedron folds (the
// sphere's map), or the nearest at the edge (a cone's).
uint texel_index(int x, int y, bool fold)
{
    if (!fold)
        return clamp(y, 0, SHADOW_N - 1) * SHADOW_N + clamp(x, 0, SHADOW_N - 1);
    if (x < 0)
    {
        x = -1 - x;
        y = SHADOW_N - 1 - y;
    }
    else if (x >= SHADOW_N)
    {
        x = 2 * SHADOW_N - 1 - x;
        y = SHADOW_N - 1 - y;
    }
    if (y < 0)
    {
        y = -1 - y;
        x = SHADOW_N - 1 - x;
    }
    else if (y >= SHADOW_N)
    {
        y = 2 * SHADOW_N - 1 - y;
        x = SHADOW_N - 1 - x;
    }
    return y * SHADOW_N + x;
}

// A lamp's beam: -axis (none: any).
float3 beam_of(float3 axis)
{
    return dot(axis, axis) > 1e-12 ? -normalize(axis) : float3(0, 0, 1);
}

// Texel t's direction in its map's frame: the octahedral square's point at its centre times the zoom.
float3 map_direction(uint t, float s)
{
    return oct_decode(((float2(t % SHADOW_N, t / SHADOW_N) + 0.5) * (2.0 / SHADOW_N) - 1.0) * s);
}

// A distance's code: 4095 of log distance from SHADOW_START_M to SHADOW_RAY_M.
uint distance_code(float d)
{
    return (uint)clamp(floor(log2(max(d, SHADOW_START_M) * (1.0 / SHADOW_START_M)) * SHADOW_PER_OCT + 0.5), 0.0, 4095.0);
}

// Whether two lamps at one place would have the same map (records' rows 1-3): both point lights (their part's frame,
// the sphere), or both cones or disks with the same zoom and beam.
bool same_map(float4 a1, float4 a2, float4 a3, float4 b1, float4 b2, float4 b3)
{
    const bool ca = a1.w > 1e-3, cb = b1.w > 1e-3;
    if (!ca || !cb)
        return !ca && !cb;
    return map_zoom(a1.w, a2.w, a3.w > 0.5) == map_zoom(b1.w, b2.w, b3.w > 0.5) &&
           dot(beam_of(a1.xyz), beam_of(b1.xyz)) >= SHADOW_SAME_BEAM;
}

// The distance to the first surface from origin along direction (unit), between t0 and t1; t1 or more: none.
float first_surface(float3 origin, float3 direction, float t0, float t1)
{
    if (!(t1 > t0))
        return t1;
    RayDesc ray;
    ray.Origin = origin;
    ray.TMin = t0;
    ray.Direction = direction;
    ray.TMax = t1;
    RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> query;
    query.TraceRayInline(g_scene, RAY_FLAG_NONE, RAY_INSTANCE_MASK, ray);
    query.Proceed();
    return query.CommittedStatus() == COMMITTED_TRIANGLE_HIT ? query.CommittedRayT() : t1;
}

// The scene's part along a ray from origin (direction a unit vector), nearer than t1. 1: its distance, its own x and
// y axes in the world made orthonormal (the first two columns of its object-to-world matrix: they turn with the
// part) and its instance id. 2: a part whose axes are the world's own (FRAME_WORLD: nothing that turns with an
// aircraft; geometry kept in the world's space would look so). 0: nothing there, or a matrix without two such axes.
uint part_frame(float3 origin, float3 direction, float t1, out float t, out float3 c0, out float3 c1, out uint id,
                out float3x4 mat)
{
    t = t1;
    c0 = float3(1, 0, 0);
    c1 = float3(0, 1, 0);
    id = 0;
    mat = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
    if (!(t1 > 0.0))
        return 0;
    RayDesc ray;
    ray.Origin = origin;
    ray.TMin = 0.0;
    ray.Direction = direction;
    ray.TMax = t1;
    RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> query;
    query.TraceRayInline(g_scene, RAY_FLAG_NONE, RAY_INSTANCE_MASK, ray);
    query.Proceed();
    if (query.CommittedStatus() != COMMITTED_TRIANGLE_HIT)
        return 0;
    const float3x4 m = query.CommittedObjectToWorld3x4();
    const float3 x = float3(m[0][0], m[1][0], m[2][0]), y = float3(m[0][1], m[1][1], m[2][1]);
    const float xx = dot(x, x), yy = dot(y, y);
    if (!(xx > 1e-12) || !(xx < 1e24) || !(yy > 1e-12) || !(yy < 1e24))
        return 0;
    const float3 a = x / sqrt(xx);
    const float3 b = y - a * dot(a, y);
    const float bb = dot(b, b);
    if (!(bb > 1e-6 * yy))
        return 0;
    const float3 c = b / sqrt(bb);
    if (a.x > 0.0 && c.y > 0.0 && max(max(abs(a.y), abs(a.z)), max(abs(c.x), abs(c.z))) < FRAME_WORLD)
        return 2;
    t = query.CommittedRayT();
    c0 = a;
    c1 = c;
    id = query.CommittedInstanceID();
    mat = m;
    return 1;
}

// The scene's part along a ray (direction a unit vector), nearer than t1: its instance id and object-to-world matrix.
bool hit_part(float3 origin, float3 direction, float t1, out uint id, out float3x4 mat)
{
    id = 0xFFFFFFFF;
    mat = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
    RayDesc ray;
    ray.Origin = origin;
    ray.TMin = 0.0;
    ray.Direction = direction;
    ray.TMax = t1;
    RayQuery<RAY_FLAG_FORCE_OPAQUE | RAY_FLAG_SKIP_PROCEDURAL_PRIMITIVES> query;
    query.TraceRayInline(g_scene, RAY_FLAG_NONE, RAY_INSTANCE_MASK, ray);
    query.Proceed();
    if (query.CommittedStatus() != COMMITTED_TRIANGLE_HIT)
        return false;
    id = query.CommittedInstanceID();
    mat = query.CommittedObjectToWorld3x4();
    return true;
}

// A 3 x 3 matrix's inverse (its rows a, b, c: the cofactors b x c, c x a, a x b as columns, over the determinant).
float3x3 inverse3(float3x3 m)
{
    const float3 r0 = cross(m[1], m[2]), r1 = cross(m[2], m[0]), r2 = cross(m[0], m[1]);
    return transpose(float3x3(r0, r1, r2)) * (1.0 / dot(m[0], r0));
}

// Whether MSFS's list left a lamp out for its view (rows 0-2 of its record; n: the copy's narrowing): its bounding
// sphere (a cone's half its range along its beam, R sqrt(1.25 - cos) across, cos its own edge's, before the narrowing,
// at least CACHE_COS_MIN; a point light's its range about it) past a side of the view (Global[134-136] the view's axes,
// [170].x and [171].y its scales) by more than its radius less CACHE_EDGE of it.
bool out_of_view(float4 r0, float4 r1, float4 r2, float n)
{
    float3 c = r0.xyz;
    float radius = r0.w;
    if (r1.w > 1e-3)
    {
        const float z = r1.w / n, w = r2.w - (1.0 - n) * z;
        radius = r0.w * sqrt(1.25 - clamp(-w / z, CACHE_COS_MIN, 1.0));
        c += beam_of(r1.xyz) * (0.5 * r0.w);
    }
    const float3 v = float3(dot(c, g_global[134].xyz), dot(c, g_global[135].xyz), dot(c, g_global[136].xyz));
    const float sx = g_global[170].x, sy = g_global[171].y;
    float past = -dot(v, normalize(float3(sx, 0.0, 1.0)));
    past = max(past, -dot(v, normalize(float3(-sx, 0.0, 1.0))));
    past = max(past, -dot(v, normalize(float3(0.0, sy, 1.0))));
    past = max(past, -dot(v, normalize(float3(0.0, -sy, 1.0))));
    return past > radius * (1.0 - CACHE_EDGE);
}

// The frame a lamp's map is traced in: the part's the lamp sits on, so that the airframe stands still in the map
// while the aircraft turns and banks (in the world's axes it turned through the map's texels: the shadows' edges
// hopped, 30 Nov). A spot's or disk's: the first part behind it along its axis within FRAME_MOUNT_M (its mount; the
// axis turns with the lamp, so it is the same point of the same part every frame; never what its beam falls on: the
// ground and the scenery ahead are another part every few metres); a point light's, or with no mount found: the
// nearest within FRAME_RAY_M in FRAME_DIRS directions. Parts with the world's own axes are passed over. t: the
// part's distance (-1: none, the world's axes); mark: (how it was found: 1 its mount, 2 the nearest, 0 not; + 4: a
// part with the world's axes was passed over) << 24 | its instance id; mat its matrix, dir the ray to it.
void lamp_frame(float3 lamp, float3 axis, bool cone, out float3 c0, out float3 c1, out float t, out uint mark,
                out float3x4 mat, out float3 dir)
{
    c0 = float3(1, 0, 0);
    c1 = float3(0, 1, 0);
    t = -1.0;
    mark = 0;
    mat = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
    dir = float3(0, 0, 1);
    if (!all(abs(lamp) < 1e30) || !all(abs(axis) < 1e30))
        return;
    float ft;
    float3 a, b;
    float3x4 fm;
    uint id, passed = 0;
    const float aa = dot(axis, axis);
    if (cone && aa > 1e-12 && aa < 1e24)
    {
        const uint found = part_frame(lamp, axis / sqrt(aa), FRAME_MOUNT_M, ft, a, b, id, fm);
        if (found == 1)
        {
            c0 = a;
            c1 = b;
            t = ft;
            mark = (1u << 24) | (id & 0xFFFFFF);
            mat = fm;
            dir = axis / sqrt(aa);
            return;
        }
        if (found == 2)
            passed = 4u << 24;
    }
    float nearest = FRAME_RAY_M;
    [loop] for (uint d = 0; d < FRAME_DIRS; ++d)
    {
        const uint found = part_frame(lamp, FRAME_DIR[d], nearest, ft, a, b, id, fm);
        if (found == 1)
        {
            c0 = a;
            c1 = b;
            t = ft;
            nearest = ft;
            mark = (2u << 24) | (id & 0xFFFFFF);
            mat = fm;
            dir = FRAME_DIR[d];
        }
        else if (found == 2)
            passed = 4u << 24;
    }
    mark |= passed;
}

// Row r of candidate i: the copy's (i < RAW_MAX) or the frame before's lamp RAW_MAX + e, as kept.
float4 cand_row(uint i, uint r)
{
    return i < RAW_MAX ? asfloat(g_buffer.Load4(RAW_REGION + RAW_HEADER + RAW_RECORD * i + 16 * r)) : s_keep[i - RAW_MAX][r];
}

// The cone sat(cos z + w)^3's solid angle (a point light's, z = 0: 4 pi sat(w)^3).
float solid_angle(float z, float w)
{
    if (!(z > 1e-3))
    {
        const float s = saturate(w);
        return 12.566370614359172 * s * s * s;
    }
    const float lo = clamp(-w / z, -1.0, 1.0), hi = clamp((1.0 - w) / z, -1.0, 1.0);
    float slo = saturate(lo * z + w), shi = saturate(hi * z + w);
    slo *= slo;
    shi *= shi;
    return 6.283185307179586 * ((shi * shi - slo * slo) / (4.0 * z) + 1.0 - hi);
}

// Candidate i's glow's power: its cone's solid angle times its brightest colour (0: not numbers).
float power_of(uint i)
{
    const float4 colour = cand_row(i, 2);
    const float power = solid_angle(cand_row(i, 1).w, colour.w) * max(colour.x, max(colour.y, colour.z));
    return power >= 0.0 && power < 1e30 && all(abs(colour.xyz) < 1e30) ? power : 0.0;
}

// ---- the texture: two octaves of value noise, periodic over the volume
uint tex_hash(uint3 c, uint seed)
{
    uint h = c.x * 0x8da6b343u ^ c.y * 0xd8163841u ^ c.z * 0xcb1ab31fu ^ seed * 0x9e3779b9u;
    h ^= h >> 15;
    h *= 0x2c1b3c6du;
    h ^= h >> 12;
    h *= 0x297a2d39u;
    h ^= h >> 15;
    return h;
}

// One octave at texel t: cells of cell texels (a power of two), smooth between their corners' values.
float tex_octave(uint3 t, uint cell, uint seed)
{
    const uint period = TEX_N / cell;
    const uint3 c0 = t / cell;
    float3 f = float3(t - c0 * cell) / float(cell);
    f = f * f * (3.0 - 2.0 * f);
    float v[8];
    for (uint k = 0; k < 8; ++k)
    {
        const uint3 c = (c0 + uint3(k & 1, (k >> 1) & 1, k >> 2)) % period;
        v[k] = float(tex_hash(c, seed) >> 8) * (1.0 / 16777216.0);
    }
    const float x00 = lerp(v[0], v[1], f.x), x10 = lerp(v[2], v[3], f.x);
    const float x01 = lerp(v[4], v[5], f.x), x11 = lerp(v[6], v[7], f.x);
    return lerp(lerp(x00, x10, f.y), lerp(x01, x11, f.y), f.z);
}

// The texture at texel t (wrapped), 0-255: about its mean 127.5.
uint tex_value(uint3 t)
{
    t %= TEX_N;
    const float v = 0.55 * tex_octave(t, 8, 1) + 0.45 * tex_octave(t, 4, 2);
    return (uint)floor(saturate((v - 0.5) * TEX_GAIN + 0.5) * 255.0 + 0.5);
}

// A texel's record: its trilinear cell's 8 corners, a byte each (x in bit 0 of the corner's number, y, z).
void tex_store(uint index)
{
    const uint3 t = uint3(index % TEX_N, (index / TEX_N) % TEX_N, index / (TEX_N * TEX_N));
    uint2 words = 0;
    for (uint k = 0; k < 8; ++k)
        words[k >> 2] |= tex_value(t + uint3(k & 1, (k >> 1) & 1, k >> 2)) << (8 * (k & 3));
    g_buffer.Store2(TEX_REGION + 8 * index, words);
}

[numthreads(SHADOW_THREADS, 1, 1)]
void main(uint3 group : SV_GroupID, uint thread : SV_GroupIndex)
{
    const uint need = LAMPS_ON_BIT | BUFFER_BIT | TLAS_BIT;
    if ((g_flags & need) != need)
        return;
    const uint frame = (g_flags >> 16) & 0xFFFF;
    const uint slot = group.x;
    // the candidates' copy (its stamp last written: a copy in the making reads as the one before)
    const uint4 raw = g_buffer.Load4(RAW_REGION);
    const bool fresh = (raw.x & 0x10000) != 0 && ((frame - raw.x) & 0xFFFF) <= LAMP_FRESH_FRAMES;
    const uint candidates = fresh ? min(raw.y, (uint)RAW_MAX) : 0;

    // the texture's volume, once (every group; its mark by group 0 below: pending in this dispatch, so that a group
    // starting after that store still writes its texels; the magic from a later frame on)
    const uint mark = g_buffer.Load(LAMP_REGION + 32);
    if (mark != TEX_MAGIC && slot < LAMP_MAX)
    {
        const uint first = slot * SHADOW_THREADS + thread;
        for (uint index = first; index < TEX_N * TEX_N * TEX_N; index += LAMP_MAX * SHADOW_THREADS)
            tex_store(index);
    }

    // the lamps of the frame before (CACHE_*, with the 24 MB buffer): each continued by the copy's candidate of its
    // kind where it is foreseen (its place, its move a frame, the camera's), or, gone from the copy, kept: if it was in
    // it CACHE_STEADY frames (not a flash) and kept no longer than CACHE_KEEP, its mount found again where foreseen
    // (the same instance: the lamp in its own space, as left), and its sphere out of the view (MSFS's list holds only
    // the lights in view; one gone in view was switched off)
    const bool cache_on = (g_flags & FIELD_BIT) != 0;
    const float3 moved = g_global[132].xyz - g_global[133].xyz;  // (the camera's move this frame)
    // the cache's halves by the tracer's runs (not by the frame's parity: frame generation presents 2 to 4 frames a
    // run, and a run writing the half it reads would race its groups): this run writes the half the last one didn't.
    // The last run's half and frame are at LAMP_REGION + 36 (group 0 stores this run's at once: a group that starts
    // after that finds its own frame there, and the half it stored, so all of them agree)
    const uint half_mark = g_buffer.Load(LAMP_REGION + 36);
    const uint last_half = (half_mark >> 16) & 1;
    const uint write_half = (half_mark & 0xFF000000) != CACHE_HALF_MAGIC ? (frame & 1)
                            : (half_mark & 0xFFFF) == (frame & 0xFFFF) ? last_half : (last_half ^ 1);
    if (cache_on && slot == 0 && thread == 0)
        g_buffer.Store(LAMP_REGION + 36, CACHE_HALF_MAGIC | (write_half << 16) | (frame & 0xFFFF));
    // (the cache's addresses at the buffer's start without it: a load the compiler hoists out of its branch stays in it)
    const uint before = cache_on ? CACHE_REGION + (write_half ^ 1) * (LAMP_MAX * CACHE_BYTES) : 0;
    const uint after = cache_on ? CACHE_REGION + write_half * (LAMP_MAX * CACHE_BYTES) : 0;
    if (thread < LAMP_MAX)
    {
        uint matched = 0xFFFFFFFF, kept = 0;
        float4 row[4] = { float4(0, 0, 0, 0), float4(0, 0, 0, 0), float4(0, 0, 0, 0), float4(0, 0, 0, 0) };
        const uint e = before + thread * CACHE_BYTES;
        // (the cache only in the 24 MB buffer: past a smaller one's end a root UAV isn't checked, the GPU faults)
        uint4 m1 = 0, m2 = 0, m3 = 0, m4 = 0;
        if (cache_on && fresh)
        {
            m1 = g_buffer.Load4(e + 64);
            m2 = g_buffer.Load4(e + 80);
            m3 = g_buffer.Load4(e + 96);
            m4 = g_buffer.Load4(e + 112);
        }
        // (written by the last run: the frames between them, at most LAMP_FRESH_FRAMES)
        const uint age = (frame - m2.w) & 0xFFFF;
        if (cache_on && fresh && (m2.w & 0x10000) != 0 && age >= 1 && age <= LAMP_FRESH_FRAMES)
        {
            for (uint r = 0; r < 4; ++r)
                row[r] = asfloat(g_buffer.Load4(e + 16 * r));
            const float3 foreseen = row[0].xyz + asfloat(g_buffer.Load3(e + 128)) - moved;
            const float3 axis_e = beam_of(row[1].xyz);
            for (uint i = 0; i < candidates && matched == 0xFFFFFFFF; ++i)
            {
                const uint a = RAW_REGION + RAW_HEADER + RAW_RECORD * i;
                const float4 c0 = asfloat(g_buffer.Load4(a)), c1 = asfloat(g_buffer.Load4(a + 16));
                if (c0.w == row[0].w && c1.w == row[1].w && asfloat(g_buffer.Load(a + 44)) == row[2].w &&
                    dot(beam_of(c1.xyz), axis_e) > 0.999 &&
                    length(c0.xyz - foreseen) <= CACHE_MATCH_M + CACHE_MATCH_PART * length(foreseen))
                    matched = i;
            }
            const bool was_kept = (m4.w & 1) != 0;
            const uint seen = m3.w & 0xFFFF, since = m3.w >> 16;
            const uint present = ((was_kept ? since : frame) - seen) & 0xFFFF;
            const uint out_for = was_kept ? ((frame - since) & 0xFFFF) : 0;
            const float reach = length(asfloat(m4.xyz));
            if (matched == 0xFFFFFFFF && (m2.w & 0x20000) != 0 && present >= CACHE_STEADY && out_for < CACHE_KEEP &&
                reach > 1e-4)
            {
                uint id;
                float3x4 m;
                if (hit_part(foreseen, asfloat(m4.xyz) / reach, reach * 1.25 + 0.25, id, m) && id == m1.w)
                {
                    const float alen = length(row[1].xyz);
                    const float3 ax = mul((float3x3)m, asfloat(m2.xyz));
                    row[0].xyz = mul(m, float4(asfloat(m1.xyz), 1.0));
                    row[1].xyz = ax * (alen / max(length(ax), 1e-12));
                    const float n = asfloat(raw.z) > 0.0 ? asfloat(raw.z) : 1.0;
                    kept = all(abs(row[0]) < 1e30) && all(abs(row[1]) < 1e30) && out_of_view(row[0], row[1], row[2], n) ? 1 : 0;
                }
            }
        }
        for (uint r = 0; r < 4; ++r)
            s_keep[thread][r] = row[r];
        s_kept[thread] = kept;
        s_matched[thread] = matched;
    }
    GroupMemoryBarrierWithGroupSync();

    // each candidate's importance (the copy's, then the kept lamps'): how bright the fog about it is from the camera
    if (thread < RAW_MAX + LAMP_MAX)
    {
        float importance = -1.0;
        if (thread < candidates || (thread >= RAW_MAX && s_kept[thread - RAW_MAX] != 0))
        {
            const float3 q = cand_row(thread, 0).xyz;
            const float4 colour = cand_row(thread, 2);
            const float brightest = max(colour.x, max(colour.y, colour.z));
            importance = brightest / (dot(q, q) + IMPORTANCE_M * IMPORTANCE_M);
            if (!(importance >= 0.0) || !(importance < 1e30) || !all(abs(colour.xyz) < 1e30) || !all(abs(q) < 1e30))
                importance = 0.0;  // (not numbers, negative, endless: last)
        }
        s_importance[thread] = importance;
    }
    GroupMemoryBarrierWithGroupSync();
    // ... its rank (ties in the list's order, the copy's first)
    if (thread < RAW_MAX + LAMP_MAX)
    {
        uint rank = 0xFFFFFFFF;
        if (thread < candidates || (thread >= RAW_MAX && s_kept[thread - RAW_MAX] != 0))
        {
            rank = 0;
            const float mine = s_importance[thread];
            for (uint i = 0; i < RAW_MAX + LAMP_MAX; ++i)
            {
                if (!(i < candidates || (i >= RAW_MAX && s_kept[i - RAW_MAX] != 0)))
                    continue;
                const float other = s_importance[i];
                if (other > mine || (other == mine && i < thread))
                    ++rank;
            }
        }
        s_rank[thread] = rank;
    }
    GroupMemoryBarrierWithGroupSync();
    // ... this group's candidate, the place whose map it uses and that map's frame, the header
    float3 frame0 = float3(1, 0, 0), frame1 = float3(0, 1, 0), frame_dir = float3(0, 0, 1);
    float frame_t = -1.0;
    uint frame_mark = 0;
    float3x4 frame_mat = float3x4(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0);
    float zoom = 1.0;
    float4 own0 = float4(0, 0, 0, 0), own1 = float4(0, 0, 0, 0);
    uint lamps = 0;
    if (thread == 0)
    {
        uint mine = 0xFFFFFFFF;
        float cut = 0.0, strongest = 0.0;
        for (uint i = 0; i < RAW_MAX + LAMP_MAX; ++i)
        {
            if (!(i < candidates || (i >= RAW_MAX && s_kept[i - RAW_MAX] != 0)))
                continue;
            ++lamps;
            const uint rank = s_rank[i];
            if (rank < LAMP_MAX)
            {
                s_slots[rank] = i;
                strongest = max(strongest, power_of(i));  // (the glow's power: the cone's z in its axis' row, its w with the colour)
            }
            if (rank == slot)
                mine = i;
            if (rank == LAMP_MAX)
                cut = s_importance[i];
        }
        uint map = slot;
        if (mine != 0xFFFFFFFF)
        {
            float4 row[4];
            for (uint r = 0; r < 4; ++r)
                row[r] = cand_row(mine, r);
            // (a lamp at the same place as one of an earlier rank, with the same map, uses its map, and with it
            // that lamp's frame: from its place and axis, below; only a lamp that traces its own map, the first such)
            own0 = row[0];
            own1 = row[1];
            zoom = map_zoom(row[1].w, row[2].w, row[3].w > 0.5);
            for (uint j = 0; j < slot; ++j)
            {
                const float4 o0 = cand_row(s_slots[j], 0), o1 = cand_row(s_slots[j], 1);
                const float4 o2 = cand_row(s_slots[j], 2), o3 = cand_row(s_slots[j], 3);
                if (!all(abs(o0.xyz - row[0].xyz) <= SHADOW_SAME_M) || !same_map(row[1], row[2], row[3], o1, o2, o3))
                    continue;
                bool owner = true;
                for (uint k = 0; k < j && owner; ++k)
                {
                    const float4 p0 = cand_row(s_slots[k], 0), p1 = cand_row(s_slots[k], 1);
                    const float4 p2 = cand_row(s_slots[k], 2), p3 = cand_row(s_slots[k], 3);
                    owner = !(all(abs(p0.xyz - o0.xyz) <= SHADOW_SAME_M) && same_map(o1, o2, o3, p1, p2, p3));
                }
                if (owner)
                {
                    map = j;
                    own0 = o0;
                    own1 = o1;
                    break;
                }
            }
            // (the copy unchanged while read, else this lamp stays as it was a frame ago; numbers only, else no lamp:
            // an empty record)
            const bool steady = mine >= RAW_MAX || g_buffer.Load(RAW_REGION) == raw.x;
            bool numbers = true;
            for (uint s = 0; s < 4; ++s)
            {
                numbers = numbers && all(abs(row[s]) < 1e30);
                s_row[s] = row[s];
            }
            if (steady && !numbers)
            {
                const uint empty = LAMP_REGION + LAMP_HEADER + LAMP_RECORD * slot;
                for (uint e = 0; e < LAMP_RECORD; e += 16)
                    g_buffer.Store4(empty + e, uint4(0, 0, 0, 0));
            }
            if (!steady || !numbers)
                mine = 0xFFFFFFFF;
            // the map's frame: of the part its lamp sits on (this lamp, or the earlier one at its place: the same
            // rays, the same frame); a cone's or disk's on its beam, turned about it by the part's
            if (mine != 0xFFFFFFFF)
                lamp_frame(own0.xyz, own1.xyz, own1.w > 1e-3, frame0, frame1, frame_t, frame_mark, frame_mat, frame_dir);
            if (mine != 0xFFFFFFFF && own1.w > 1e-3)
            {
                const float3 beam = beam_of(own1.xyz);
                const float3 pick = abs(dot(beam, frame0)) < 0.9 ? frame0 : frame1;
                frame0 = normalize(pick - beam * dot(beam, pick));
                frame1 = cross(beam, frame0);
            }
        }
        s_frame[0] = frame0;
        s_frame[1] = frame1;
        s_frame[2] = cross(frame0, frame1);
        s_zoom = zoom;
        s_mine = mine;
        s_map = map;
        s_cut = cut;
        s_strongest = strongest;
        if (slot == 0)
        {
            // the fog at the camera: the fog record's mean over its fresh points out of the cockpit
            float total = 0.0, points = 0.0;
            for (uint p = 0; p < FOG_POINTS; ++p)
            {
                const float4 v = asfloat(g_buffer.Load4(FOG_REGION + p * FOG_POINT_BYTES));
                const uint4 w = g_buffer.Load4(FOG_REGION + p * FOG_POINT_BYTES + 16);
                const bool ok = (w.x & 0x10000) != 0 && ((frame - w.x) & 0xFFFF) <= FOG_FRESH_FRAMES &&
                                asfloat(w.y) >= FOG_COCKPIT_M;
                total += ok ? max(v.x, 0.0) : 0.0;
                points += ok ? 1.0 : 0.0;
            }
            const float near_sigma = total / max(points, 1.0);
            // the texture's offset: the cloud stays in the air, so it moves against the camera (Global[133]: where
            // the camera was a frame ago, from where it is); once a frame; a cut moves nothing
            const uint4 before = g_buffer.Load4(LAMP_REGION);
            float3 offset = asfloat(g_buffer.Load3(LAMP_REGION + 16));
            if ((before.x & LAMP_STAMP_BIT) == 0 || !all(abs(offset) < 1e30))
                offset = 0.0;
            float3 move = g_global[132].xyz - g_global[133].xyz;
            float travel = length(move);
            if (!(travel <= TEX_CUT_M))
            {
                move = 0.0;
                travel = 0.0;
            }
            // ... and its streaks: faster than TEX_STREAK texels a frame it stretches along the camera's way, so it
            // passes at that pace (more would only flicker): the merge takes the lattice coordinates' part along g
            // away, g = sqrt(1 - 1 / k) times the way's direction, eased in; the offset moves by the stretched move
            float3 streak = asfloat(g_buffer.Load3(LAMP_REGION + 48));
            if ((before.x & LAMP_STAMP_BIT) == 0 || !(dot(streak, streak) < 1.0))
                streak = 0.0;
            if ((before.x & LAMP_STAMP_BIT) == 0 || (before.x & 0xFFFF) != frame)
            {
                const float3 turned = float3(dot(TEX_ROT0, move), dot(TEX_ROT1, move), dot(TEX_ROT2, move));
                if (travel > TEX_STILL_M)
                {
                    const float k = max(travel * (1.0 / (TEX_TEXEL_M * TEX_STREAK)), 1.0);
                    streak = lerp(streak, turned * (sqrt(1.0 - 1.0 / k) / travel), TEX_STREAK_BLEND);
                }
                const float3 passed = turned - streak * dot(streak, turned);
                offset = frac((offset + passed * (1.0 / TEX_TEXEL_M)) * (1.0 / TEX_N)) * TEX_N;
            }
            // ... its strength: the setting
            const float strength = fresh ? clamp(asfloat(g_buffer.Load(RAW_REGION + 16)), 0.0, TEX_MAX) : 0.0;
            const float glow = fresh ? max(asfloat(raw.w), 0.0) : 0.0;
            g_buffer.Store4(LAMP_REGION, uint4((frame & 0xFFFF) | LAMP_STAMP_BIT, min(lamps, (uint)LAMP_MAX), asuint(glow),
                                               asuint(strength)));
            g_buffer.Store4(LAMP_REGION + 16, asuint(float4(offset, near_sigma)));
            const bool written = mark == TEX_MAGIC ||
                                 ((mark & 0xFFFF0000) == TEX_PENDING && (mark & 0xFFFF) != (frame & 0xFFFF));
            // (one word: + 36 is the cache's half)
            g_buffer.Store(LAMP_REGION + 32, written ? TEX_MAGIC : (TEX_PENDING | (frame & 0xFFFF)));
            g_buffer.Store4(LAMP_REGION + 48, asuint(float4(streak, 0.0)));
            // (the maps' header, for the captures: this frame's, from that copy)
            g_buffer.Store4(SHADOW_REGION, uint4((frame & 0xFFFF) | 0x10000, raw.x, min(lamps, (uint)LAMP_MAX), 0));
        }
    }
    GroupMemoryBarrierWithGroupSync();
    // (a slot without a lamp: its cache entry none)
    if (cache_on && thread == 0 && slot < LAMP_MAX && s_mine == 0xFFFFFFFF)
        g_buffer.Store(after + slot * CACHE_BYTES + 92, 0);
    if (slot >= LAMP_MAX || s_mine == 0xFFFFFFFF)
        return;
    const float3 lamp = s_row[0].xyz;
    const float3 axis = s_row[1].xyz;
    const bool cone = s_row[1].w > 1e-3;
    const bool own_map = s_map == slot;

    // a spot's axis: how far it runs free (the lamp shines along -axis); a point light: how much of it gets out (rays
    // in FRAME_DIRS of its map's frame: they turn with the aircraft; the camera has no say, 1 Dec)
    if (thread < AXIS_PROBES)
    {
        float reach = SHADOW_RAY_M;
        if (cone)
        {
            const float3 along = dot(axis, axis) > 1e-12 ? -normalize(axis) : float3(0, 0, 1);  // (no axis: any)
            // (about the axis by the map's frame: the same directions of the airframe however it turns)
            const float3 side = normalize(abs(dot(along, s_frame[0])) < 0.9 ? cross(along, s_frame[0]) : cross(along, s_frame[1]));
            const float3 up = cross(along, side);
            float3 direction = along;
            if (thread > 0)
                direction = normalize(along + AXIS_PROBE_TAN * ((thread & 1) != 0 ? side : up) * (thread > 2 ? -1.0 : 1.0));
            reach = first_surface(lamp, direction, SHADOW_START_M, SHADOW_RAY_M);
        }
        s_probe[thread] = reach;
    }
    else if (thread < AXIS_PROBES + FRAME_DIRS)
    {
        float reach = SHADOW_RAY_M;
        if (!cone)
        {
            const float3 n = FRAME_DIR[thread - AXIS_PROBES];
            reach = first_surface(lamp, s_frame[0] * n.x + s_frame[1] * n.y + s_frame[2] * n.z, SHADOW_START_M, SHADOW_RAY_M);
        }
        s_probe[thread] = reach;
    }

    // the map's rays: the texels' directions in the map's frame, from just past the lamp's own fitting; the nearest
    // surface's code (SHADOW_NONE: none to SHADOW_RAY_M)
    if (own_map)
    {
        const float3 f0 = s_frame[0], f1 = s_frame[1], f2 = s_frame[2];
        const float s = s_zoom;
        for (uint t = thread; t < SHADOW_N * SHADOW_N; t += SHADOW_THREADS)
        {
            const float3 n = map_direction(t, s);
            const float d = first_surface(lamp, f0 * n.x + f1 * n.y + f2 * n.z, SHADOW_START_M, SHADOW_RAY_M);
            s_ta[t] = d < SHADOW_RAY_M ? distance_code(d) : SHADOW_NONE;
        }
    }
    GroupMemoryBarrierWithGroupSync();

    // each texel the nearest of its neighbourhood (SHADOW_ERODE; across the sphere's folds, a cone's edges clamped):
    // slits closed
    const bool fold = s_zoom >= 1.0;
    if (own_map)
    {
        for (uint e = thread; e < SHADOW_N * SHADOW_N; e += SHADOW_THREADS)
        {
            const int x = int(e % SHADOW_N), y = int(e / SHADOW_N);
            uint nearest = SHADOW_NONE;
            for (int b = -SHADOW_ERODE; b <= SHADOW_ERODE; ++b)
                for (int a = -SHADOW_ERODE; a <= SHADOW_ERODE; ++a)
                    nearest = min(nearest, s_ta[texel_index(x + a, y + b, fold)]);
            s_tb[e] = nearest;
        }
    }
    GroupMemoryBarrierWithGroupSync();

    // the penumbra, across: the blocked texels' weight (SHADOW_W), the nearest and farthest of their codes
    if (own_map)
    {
        for (uint e = thread; e < SHADOW_N * SHADOW_N; e += SHADOW_THREADS)
        {
            const int x = int(e % SHADOW_N), y = int(e / SHADOW_N);
            float weight = 0.0;
            uint lo = SHADOW_NONE, hi = 0;
            for (int i = -SHADOW_TAPS; i <= SHADOW_TAPS; ++i)
            {
                const uint c = s_tb[texel_index(x + i, y, fold)];
                if (c != SHADOW_NONE)
                {
                    weight += SHADOW_W[abs(i)];
                    lo = min(lo, c);
                    hi = max(hi, c);
                }
            }
            s_tf[e] = weight;
            s_ta[e] = lo | (hi << 16);
        }
    }
    GroupMemoryBarrierWithGroupSync();

    // ... and down: the map's words, the weight in 8 bits, the codes in 12 each (none: 4095)
    if (own_map)
    {
        const uint base = SHADOW_MAPS + SHADOW_MAP_BYTES * slot;
        for (uint e = thread; e < SHADOW_N * SHADOW_N; e += SHADOW_THREADS)
        {
            const int x = int(e % SHADOW_N), y = int(e / SHADOW_N);
            float weight = 0.0;
            uint lo = SHADOW_NONE, hi = 0;
            for (int j = -SHADOW_TAPS; j <= SHADOW_TAPS; ++j)
            {
                const uint k = texel_index(x, y + j, fold);
                weight += SHADOW_W[abs(j)] * s_tf[k];
                lo = min(lo, s_ta[k] & 0xFFFF);
                hi = max(hi, s_ta[k] >> 16);
            }
            if (lo == SHADOW_NONE)
                hi = lo = 4095;
            g_buffer.Store(base + 4 * e, (uint)floor(saturate(weight) * 255.0 + 0.5) | (lo << 8) | (hi << 20));
        }
    }

    // the lamp's record
    if (thread == 0)
    {
        // its share of the selection: fading out toward the first one left out
        const float importance = s_importance[s_mine];
        const float share = s_cut > 0.0 ? saturate((importance / s_cut - 1.0) * (1.0 / RANK_FADE)) : 1.0;
        // the part of its probes that run free (a spot's along its axis, a point light's all about it) and the
        // others' mean length
        float blocked = 0.0, length_ = 0.0;
        const uint first = cone ? 0 : AXIS_PROBES, probes = cone ? AXIS_PROBES : FRAME_DIRS;
        for (uint k = 0; k < probes; ++k)
        {
            const float reach = s_probe[first + k];
            if (reach < SHADOW_RAY_M)
            {
                blocked += 1.0;
                length_ += reach;
            }
        }
        const float open = 1.0 - blocked / float(probes);
        length_ = blocked > 0.0 ? length_ / blocked : 0.0;
        // the glow's power factor; none for a glow far weaker than the strongest lamp's (its cost in the merge saved)
        const float mine_power = power_of(s_mine);
        const bool glows = mine_power > 0.0 && mine_power >= GLOW_CUT * s_strongest;
        const float power = glows ? solid_angle(s_row[1].w, s_row[2].w) * GLOW_FACTOR : 0.0;
        const uint address = SHADOW_MAPS + SHADOW_MAP_BYTES * s_map;
        const uint a = LAMP_REGION + LAMP_HEADER + LAMP_RECORD * slot;
        g_buffer.Store4(a, asuint(s_row[0]));
        g_buffer.Store4(a + 16, asuint(s_row[1]));
        g_buffer.Store4(a + 32, asuint(float4(max(s_row[2].xyz, 0.0) * share, s_row[2].w)));
        g_buffer.Store4(a + 48, asuint(s_row[3]));
        g_buffer.Store4(a + 64, uint4(asuint(length_), asuint(power), address, asuint(open)));
        g_buffer.Store(SHADOW_REGION + 16 + 4 * slot, s_map);
        // ... and its map's frame and zoom, for the merge's lookups (the part's mark for the captures)
        const uint fa = FRAME_REGION + FRAME_BYTES * slot;
        g_buffer.Store4(fa, uint4(asuint(s_frame[0]), asuint(s_zoom)));
        g_buffer.Store4(fa + 16, uint4(asuint(s_frame[1]), frame_mark));
        // ... and its entry for the next frame (CACHE_*): its rows; the lamp in its mount's own space (its place, its
        // axis, the mount's point the ray met) and that instance; when first in the list, since when kept (if kept);
        // the ray to the mount; its move this frame (the one it continues: from where that was, and the camera's)
        if (cache_on)
        {
            uint e = 0xFFFFFFFF;
            if (s_mine >= RAW_MAX)
                e = s_mine - RAW_MAX;
            for (uint k = 0; k < LAMP_MAX && e == 0xFFFFFFFF; ++k)
                if (s_matched[k] == s_mine)
                    e = k;
            uint seen = frame & 0xFFFF, since = 0, flags = 0;
            float3 vel = 0.0;
            if (e != 0xFFFFFFFF)
            {
                const uint4 m3 = g_buffer.Load4(before + e * CACHE_BYTES + 96);
                const uint4 m4 = g_buffer.Load4(before + e * CACHE_BYTES + 112);
                seen = m3.w & 0xFFFF;
                vel = s_row[0].xyz - asfloat(g_buffer.Load3(before + e * CACHE_BYTES)) + moved;
                if (s_mine >= RAW_MAX)
                {
                    flags = 1;
                    since = (m4.w & 1) != 0 ? (m3.w >> 16) : (frame & 0xFFFF);
                }
            }
            const bool mount = (frame_mark >> 24 & 3) != 0;
            float3 pl = 0.0, al = 0.0, hl = 0.0, hoff = 0.0;
            if (mount)
            {
                const float3x3 inv = inverse3((float3x3)frame_mat);
                const float3 tr = float3(frame_mat[0][3], frame_mat[1][3], frame_mat[2][3]);
                const float3 hit = own0.xyz + frame_dir * frame_t;
                pl = mul(inv, s_row[0].xyz - tr);
                al = mul(inv, s_row[1].xyz);
                hl = mul(inv, hit - tr);
                hoff = hit - s_row[0].xyz;
            }
            const uint c = after + slot * CACHE_BYTES;
            for (uint r = 0; r < 4; ++r)
                g_buffer.Store4(c + 16 * r, asuint(s_row[r]));
            g_buffer.Store4(c + 64, uint4(asuint(pl), frame_mark & 0xFFFFFF));
            g_buffer.Store4(c + 80, uint4(asuint(al), (frame & 0xFFFF) | 0x10000 | (mount ? 0x20000 : 0)));
            g_buffer.Store4(c + 96, uint4(asuint(hl), seen | (since << 16)));
            g_buffer.Store4(c + 112, uint4(asuint(hoff), flags));
            g_buffer.Store4(c + 128, uint4(asuint(vel), 0));
        }
    }
}
