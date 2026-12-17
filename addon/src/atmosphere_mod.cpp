// AtmosphereMod: ReShade add-on for MSFS 2024.
//
//  - logs every pipeline the game creates, by CRC32 of its shaders (joined
//    against shader_names.tsv written by tools/build_shaders.py), plus root
//    signature layouts and dispatch sizes of the atmosphere and weather-volume
//    passes, draws of the sim's radar shaders, and every distinct 3D texture
//  - swaps compute pipelines for replacements (<DataPath>/shaders/0x<crc>.cso)
//    at bind time, so they can be toggled and hot-reloaded in game
//  - does the same for graphics pipelines whose pixel shader has a
//    replacement (the patched ps_deferredRendering, tools/patch_dxil.py, and
//    an optional ph_rain_radar_horz replacement). The copy is built from the
//    game's own pipeline description when it is created, so F10 reloads only
//    its tunables, not its shader.
//  - appends our own parameters to the game's global compute root signature:
//    16 root constants at b0 space50 (ModParams: tunables + capture flag), a
//    root UAV at u0 space50 (debug buffer), a root CBV at b1 space50 (cloud
//    tunables C0..C35, from an upload ring) and a root SRV at t0 space50 (MSFS's
//    TLAS): 28 of the 64 dwords. Replacement shaders write the game constants
//    they see into the debug buffer, which is read back on capture. The global
//    graphics root signature gets the first two parameters (the radar replica
//    captures from its pixel shader).
//
// Hotkeys, by default (the EFB app's Hotkeys tab changes them: hotkeys.h):
//  Ctrl+Shift+F9  toggle replacements (A/B against stock)
//  Ctrl+Shift+F10 reload replacement shaders and tunables.ini from disk
//  Ctrl+Shift+F11 capture the constants our replacements see
//  Ctrl+Shift+F12 the draws' GPU times
//  (none)         the in-cloud fog off for now, and on again
//
// Output goes to <DataPath>/logs. DataPath comes from [ATMOSPHEREMOD] DataPath
// in ReShade.ini, defaulting to an AtmosphereMod folder next to this add-on.
// The root-signature change is opt-in: [ATMOSPHEREMOD] InjectRootSignature=1
// (compute), plus InjectGraphicsRootSignature=1 for the graphics one.
// (An early version crashed the sim at startup, so it stays opt-in.)

#include <reshade.hpp>
#include <d3d12.h>

#include "ab_test.h"
#include "cloud_constants.h"
#include "cloud_stations.h"
#include "file_dialog.h"
#include "glow_map.h"
#include "hotkeys.h"
#include "ozone_climatology.h"
#include "perf_report.h"
#include "recorder.h"
#include "screen_shot.h"
#include "settings_bridge.h"
#include "weather_feed.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <cinttypes>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <mutex>
#include <set>
#include <shared_mutex>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <thread>
#include <vector>

using namespace reshade::api;
namespace fs = std::filesystem;

extern "C" __declspec(dllexport) const char *NAME = "AtmosphereMod";
extern "C" __declspec(dllexport) const char *DESCRIPTION =
    "Experimental atmosphere and clouds for MSFS 2024: layered haze, sky colours, cloud lighting and "
    "METAR-driven clouds. Ctrl+Shift+F9 switches to stock.";

namespace
{
// Passes logged in detail: dispatch and draw sizes (dispatches.tsv) and rates
// (dispatch_rates.log).
// Drawn after the clouds, fogged by their distance (tools/patch_dxil.py patch_forward_fog).
const std::unordered_set<std::string> kForwardFogEntries = {"ph_base", "ph_particle", "ph_billboard_lights",
                                                             "ph_macro_lights"};

const std::unordered_set<std::string> kWatchedEntries = {
    // atmosphere
    "ch_transmittance_lut", "ch_multi_scatt", "ch_sky_view", "ch_camera_volume",
    "ch_sky", "ch_atmosphereLight", "ch_sunMoonExtinctionMap",
    "ph_globalCloudAtmospherics", "cs_compute_scattered_light_and_extinction",
    "cs_integrate_scattering_and_transmittance", "ch_volumetric_clouds_render",
    // the sim's own fog/haze, which may overlap ours
    "ch_raymarched_fog_generate_fogmap", "ch_raymarched_fog_render", "ch_raymarched_fog_reproject",
    // the sun's shadow maps (for the aircraft's shadow on clouds)
    "ch_deferred_shadows",
    // ... and the sim's other shadow passes: which one draws the aircraft's own shadow?
    "ch_raymarched_shadows", "ch_raymarched_shadows_accumulate", "ch_indirect_capsule_shadowing", "ch_shadow",
    "cs_directional_shadow_accumulate", "ch_shadow_map_min_max", "ch_shadow_map_min_max_array",
    "ch_shadow_map_min_max_cube",
    "cs_gather_participating_media_properties", "cs_fill_extinction_clipmap",
    // the weather volume and its derived products
    "ch_cloudDensity", "ch_cloudMips", "ch_cloudLightMap",
    // the sim's weather radar: graphics pipelines, tracked even without a replacement
    "ph_rain_radar_horz", "ph_rain_radar_vert", "ph_rain_top",
};

// Must match the patched shaders' ModParams (tools/patch_dxil.py prologue_lines).
// The register space of the mod's root parameters: [ATMOSPHEREMOD] RegisterSpace, which the installer sets along with
// the patched shaders (--renodx, tools/install.py); a replacement in another space than this fails to create and stays stock.
uint32_t g_mod_space = 50;
constexpr uint32_t kTunableCount = 14;  // T0..T13
struct ModParams
{
    uint32_t debug_capture = 0;  // bit 0: capture armed; bit 1: radar draw (R0..R13 below); bit 2: 16 KB debug buffer (compute)
    uint32_t frame = 0;
    float extra[2] = {};      // T12 and the ozone scale (push_mod_args; radar draws: R12, R13)
    float tunables[12] = {};  // T0..T11
};
static_assert(sizeof(ModParams) == 64);
// Cloud tunables C0..C35 (tunables.ini). Compute only: a root CBV at b1
// space50 (CloudParams, C0..C35 by index, the spare values 0), read by the
// patched cloud renderer, cloud generator, ch_deferred_shadows and the
// transmittance LUT (tools/patch_dxil.py, cloud_prologue_lines). It points at
// a slot of an upload buffer the present thread writes when they change
// (write_cloud_settings), each change to the next slot: a command list keeps
// the slot it was recorded with, and the GPU, a few frames behind at most, is
// done with it long before the ring comes round again. (They were 36 root
// constants until 0.7.2: the root signature's 64 dwords were then all but full.)
// C32 (thunderstorms) reaches the shaders as ModParams' DebugCapture bit 8
// (push_mod_args); C35 (developers: > 0 tints what the forward pass fogs, as
// the graphics DebugCapture bit 13; < 0 turns that fog off) likewise.
constexpr uint32_t kCloudTunableCount = 36;
// A slot: C0..C35, then the cloud constants computed from them (cloud_constants.h: what the cloud shaders read
// instead of computing in every thread), patch_dxil.py's CLOUD_PARAMS_SIZE in all; a multiple of D3D12's 256-byte
// constant buffer alignment, with room to grow.
constexpr uint32_t kCloudSettingsSlotBytes = 1024;
constexpr uint32_t kCloudSettingsSlots = 256;
// (one spare slot at the end keeps even a longer read inside the buffer)
constexpr uint64_t kCloudSettingsBytes = uint64_t(kCloudSettingsSlots + 1) * kCloudSettingsSlotBytes;
static_assert(cloud_constants::kTunables == kCloudTunableCount);
static_assert(cloud_constants::kCbufferBytes <= kCloudSettingsSlotBytes &&
              (kCloudTunableCount + cloud_constants::kCount) * 4 <= cloud_constants::kCbufferBytes);
constexpr uint32_t kDebugMagic = 0x4F4D5441;  // 'ATMO'
// (bits 6, 7 and 12 below: the weather volume, the cloud types, the in-cloud fog's field)
// (from 14 Dec 2026 32 MB: the last 8 for the light points' capture, kLightPointRegion)
// (from 16 Dec 2026 40 MB: 8 for the airport glow map, kGlowRegion; 52 MB: the last 12 its lattice, kGlowLatticeRegion)
constexpr uint32_t kDebugBufferSize = 52 * 1024 * 1024;
// Regions: uint4(stamp, register count, 0, 0) then float4 registers.
constexpr uint32_t kDebugRegionSkyAtmosphere = 16;  // ch_transmittance_lut, 13 registers
constexpr uint32_t kDebugRegionCamera = 256;        // ch_camera_volume, 16 registers
constexpr uint32_t kDebugRegionRadar = 1024;        // ph_rain_radar_horz, 22 registers
// ch_deferred_shadows (patched, tools/patch_dxil.py patch_shadow_capture):
// StructShadowReceiveConstant_Z (43 registers), then 4 cascades x 16 x 16
// shadow-map depths around the camera, 6 m apart.
constexpr uint32_t kDebugRegionShadow = 2048;
constexpr uint32_t kDebugRegionShadowGrid = 4096;
constexpr uint32_t kShadowGrid = 16;
// With DebugCapture bit 3: each cascade whole as a 192 x 192 image of
// float2(max, smallest non-empty depth) over 8 x 8 texels, and the pass's
// output (sun visibility) at every 8th screen pixel, rows of 512.
constexpr uint32_t kDebugRegionShadowImage = 0x10000;
constexpr uint32_t kShadowImage = 192;
constexpr uint32_t kDebugRegionShadowMask = 0x140000;
constexpr uint32_t kShadowMaskStride = 512;
constexpr uint32_t kShadowMaskRows = 320;
constexpr uint32_t kShadowMaskStep = 8;
// With DebugCapture bit 4 (a 4 MB buffer), passes patched with
// tools/patch_dxil.py patch_output_capture dump their output at every 8th
// pixel (rows of 512, from region + 512) and their pass cbuffer (16
// registers from region + 16); header uint4(stamp, 512, 320, cbuffer bytes).
struct OutputCapture
{
    const char *entry;
    uint32_t region;
};
constexpr OutputCapture kOutputCaptures[] = {
    { "ch_raymarched_shadows", 0x200000 },
    { "ch_raymarched_shadows_accumulate", 0x2C0000 },
};
constexpr uint32_t kOutputMaskOffset = 512;
constexpr uint32_t kOutputRegisters = 16;
// The aircraft's live shadow window (patch_dxil.py SIL_REGION): written by
// ch_deferred_shadows every frame with bit 4, read by the clouds. Header
// (flag, c0, dpm, camera depth; rows U, V, D; cascade, W, A, frame), then a
// coverage pyramid of 7 levels from 256 x 256.
constexpr uint32_t kShadowWindowRegion = 0x380000;
constexpr uint32_t kShadowWindowHeader = 96;  // ... then the direct sunlight at the camera and the header's frame
constexpr uint32_t kShadowWindowN0 = 256;
constexpr uint32_t kShadowWindowBytes = kShadowWindowHeader + 4 * (65536 + 16384 + 4096 + 1024 + 256 + 64 + 16);
// On capture with bit 4: the whole Global cbuffer as ch_deferred_shadows sees it
// (header uint4(stamp, 300, 0, 0) then 300 float4), written to <id>_global.txt.
constexpr uint32_t kDebugRegionGlobal = 0x3E0000;
constexpr uint32_t kGlobalRegisters = 300;
static_assert(kShadowWindowRegion + kShadowWindowBytes <= kDebugRegionGlobal);
static_assert(kDebugRegionGlobal + 16 + 16 * kGlobalRegisters <= kDebugBufferSize);
constexpr uint32_t kRadarRegisters = 22;
// While radar draws carry the capture flag, wait this long for the radar
// region before writing the capture without it.
constexpr uint64_t kCaptureRadarWaitFrames = 300;
// The weather volume generator (ch_cloudDensity, patched with patch_dxil.py
// patch_cloud_gen_capture), on capture with DebugCapture bit 6 (a 16 MB
// buffer): its constants, input textures (weather maps, shape noise, coverage
// curve, precipitation maps) and output, from kCloudGenRegion (layout in
// patch_dxil.py), written raw to <id>_clouds.bin for tools/cloud_capture_view.py.
// Header uint4(stamp, version, flags, threads per axis); getDimensions of
// t4, t5, t6, t7, t2, t3 at +16; User[0..63] at +128; PostProcess[0..51] at +1152.
// It runs only every ~25 frames, so a capture waits for it a while.
constexpr uint32_t kCloudGenRegion = 0x400000;
constexpr uint32_t kCloudGenBytes = 0xAC3000;
// The METAR anchoring's station table (weather_feed.h cloud_anchor_table,
// patch_dxil.py ANCHOR_TABLE), which the generator reads: the add-on copies it
// in whenever it changes. Inside the captured range, so captures carry it.
constexpr uint32_t kCloudGenAnchor = 0xAC1000;
static_assert(kCloudGenAnchor + weather::kAnchorTableBytes <= kCloudGenBytes);
constexpr uint32_t kAnchorUploadSlots = 4;    // a ring, so a copy in flight keeps its source
constexpr uint64_t kAnchorUploadFrames = 8;   // at most this often (the volume is rebuilt every ~25 frames)
constexpr uint32_t kCloudGenCloud = 3072;  // the cloud constants C0..C35 as the generator sees them
constexpr uint32_t kCloudGenDims = 16;
constexpr uint32_t kCloudGenUser = 128;
constexpr uint32_t kCloudGenPost = 1152;
constexpr uint64_t kCaptureCloudWaitFrames = 300;
// ... and the cloud renderer's own User cbuffer (ch_volumetric_clouds_render:
// its thin layer at User[9], User[10]), 64 registers after a stamp, with bit 4.
constexpr uint32_t kCloudUserRegion = 0x3E2000;
constexpr uint32_t kCloudUserRegisters = 64;
// ... then its sky light: SH elements 0 and 1 (144 bytes each: R, G, B, A,
// 9 coefficients each); element 1 lights the clouds.
constexpr uint32_t kCloudShRegion = kCloudUserRegion + 16 + 16 * kCloudUserRegisters;
constexpr uint32_t kCloudShStride = 144;
static_assert(kDebugRegionGlobal + 16 + 16 * kGlobalRegisters <= kCloudUserRegion);
static_assert(kCloudShRegion + 2 * kCloudShStride <= kCloudGenRegion);
static_assert(kCloudGenRegion + kCloudGenBytes <= kDebugBufferSize);
// The fog around the camera for see-through surfaces (patch_dxil.py
// FOG_REGION): the cloud renderer records, every frame, its first march
// step's extinction and radiance at 4 screen points, float4 then uint frame
// | 0x10000, 32 bytes each; then the cloud merge its factor from the clouds'
// colour to the scene's (FOG_SCALE: float, uint frame | 0x10000); the patched
// forward pass (ph_base) reads them.
constexpr uint32_t kFogRegion = 0x3E3000;
constexpr uint32_t kFogPoints = 4;
constexpr uint32_t kFogPointBytes = 32;
constexpr uint32_t kFogScale = kFogRegion + kFogPoints * kFogPointBytes;
// The merge's fog colour grid (patch_dxil.py FOG_GRID): per cell float4(colour, alpha).
constexpr uint32_t kFogGrid = kFogRegion + 0x100, kFogGridX = 32, kFogGridY = 18;
static_assert(kFogScale + 8 <= kFogGrid);
static_assert(kCloudShRegion + 2 * kCloudShStride <= kFogRegion);
static_assert(kFogGrid + kFogGridX * kFogGridY * 16 <= kCloudGenRegion);
// Cloud types (patch_dxil.py TYPES_REGION): the generator writes per-slice type
// weights on a 128 x 128 grid over the weather volume (header uint4(magic,
// frame, threads per axis, f32 64 / N), then 128 x 128 x 32 RGBA8) with
// DebugCapture bit 7, and the cloud renderer reads them. Captures write it to
// <id>_types.bin.
constexpr uint32_t kCloudTypesRegion = 0x1000000;
constexpr uint32_t kCloudTypesMagic = 0x45505954;  // 'TYPE'
constexpr uint32_t kCloudTypesBytes = 16 + 4 * 128 * 128 * 32;
// ... followed by the storm cells' anvils on the same grid (float2: level, cover), for the
// renderer's cirrus (tools/patch_dxil.py ANVIL_REGION), and their towers' marks (float2: mark,
// base), for its sky light (TOWER_REGION); captures append both to <id>_types.bin.
constexpr uint32_t kCloudAnvilBytes = 2 * 8 * 128 * 128;
static_assert(kCloudGenRegion + kCloudGenBytes <= kCloudTypesRegion);
static_assert(kCloudTypesRegion + kCloudTypesBytes + kCloudAnvilBytes <= kDebugBufferSize);
// The light list's capture (patch_dxil.py LIGHT_LIST_REGION; developer builds, with bit 7): the sim's local lights
// as cs_ApplyLights reads them (CBufferLightList_Z), uint4 (stamp, count, registers, 0), then every register from
// +256, written raw to <id>_lights.f32 for tools/light_list_view.py.
constexpr uint32_t kLightListRegion = 0x1250000, kLightListBytes = 256 + 64528;
static_assert(kCloudTypesRegion + kCloudTypesBytes + kCloudAnvilBytes <= kLightListRegion);
static_assert(kLightListRegion + kLightListBytes <= 0x1300000);  // (patch_dxil.py CAMVOL_TINT_REGION's, every frame)
// The aircraft lights in cloud (patch_dxil.py LAMP_*, FOG_PROFILE_*; g_own_lights): every frame cs_ApplyLights copies
// the sim's lights the mod stands in for to kLampRawRegion (a header of 32 bytes, then up to 192 + 1 records of 64),
// the mod's tracer (below) writes the 32 most important of them for the clouds' merge to kLampRegion (a header of 64
// bytes, records of 80), the cloud renderer its fog profile (160 x 90 cells of 32 bytes, between the weather volume
// and the cloud types). Captures write them as <id>_lamps_raw.f32, <id>_lamps.f32 and <id>_fog_profile.f32.
constexpr uint32_t kLampRegion = 0x1260000, kLampBytes = 64 + 32 * 80;
constexpr uint32_t kLampRawRegion = 0x1241000, kLampRawBytes = 32 + 193 * 64;
static_assert(kCloudTypesRegion + kCloudTypesBytes + kCloudAnvilBytes <= kLampRawRegion &&
              kLampRawRegion + kLampRawBytes <= kLightListRegion);
static_assert(kLightListRegion + kLightListBytes <= kLampRegion && kLampRegion + kLampBytes <= 0x1300000);
// ... and the cloud's wisps in their beams (patch_dxil.py LAMP_TEX_*): the tracer writes its texture's volume here
// once (32^3 texels of 8 bytes, between the fog profile and the cloud types).
constexpr uint32_t kLampTexRegion = 0xF80000, kLampTexBytes = 8 * 32 * 32 * 32;
constexpr uint32_t kFogProfileRegion = 0xF00000, kFogProfileBytes = 160 * 90 * 32;
static_assert(kCloudGenRegion + kCloudGenBytes <= kFogProfileRegion &&
              kFogProfileRegion + kFogProfileBytes <= kLampTexRegion && kLampTexRegion + kLampTexBytes <= kCloudTypesRegion);
// The in-cloud fog's field (patch_dxil.py FOG_FIELD_*): 64 x 32 x 64 lattice points of 16 bytes around the camera,
// after the camera volume's tints; the cloud renderer fills and reads it while compute DebugCapture has kFogFieldBit
// (this buffer holds it: shaders under an older add-on's 20 MB keep the fog's earlier fade). Captures write it as
// <id>_fog_field.bin.
constexpr uint32_t kFogFieldRegion = 0x1400000, kFogFieldBytes = 64 * 32 * 64 * 16;
static_assert(0x1300000 + 32 * 32 * 64 * 16 <= kFogFieldRegion && kFogFieldRegion + kFogFieldBytes <= kDebugBufferSize);
constexpr uint32_t kFogFieldBit = 1u << 12;   // compute DebugCapture (FOG_FIELD_BIT)
// The sim's light points on capture (developers: tools/patch_dxil.py patch_light_points, LIGHT_POINT_REGION):
// the buffer's last 8 MB, a header's record (word 1: the count of records ever written) and kLightPointSlots
// records of kLightPointBytes, written by the light points' vertex shaders while graphics DebugCapture has
// bits 0, 6 and kLightPointsBit. Captures write this capture's records as <id>_light_points.bin.
constexpr uint32_t kLightPointRegion = 0x1800000, kLightPointBytes = 128, kLightPointSlots = 65535;
static_assert(kLightPointRegion >= 24u * 1024 * 1024 &&
              kLightPointRegion + (kLightPointSlots + 1) * kLightPointBytes <= kDebugBufferSize);
constexpr uint32_t kLightPointsBit = 1u << 7;  // graphics DebugCapture (LIGHT_POINT_BITS)
// The airport glow map (advance_ground_glow): its region after the light points', the anchor's words in their header
constexpr uint32_t kGlowRegion = 0x2000000, kGlowBytes = glow_map::kHeaderBytes + glow_map::kDataBytes;
constexpr uint32_t kLightAnchor = kLightPointRegion + 32;
// The lights' aureoles in fog (developers; patch_dxil.py LIGHT_AUREOLE): float strength, width (radians), reach (the
// widened quad's angle's tangent), forward share
constexpr uint32_t kLightAureole = kLightPointRegion + 64;
constexpr uint32_t kLightLevel = kLightAureole + 16;  // (patch_dxil.py LIGHT_LEVEL; uploaded with the aureoles' settings)
constexpr uint32_t kGlowReadbackBytes = (kLightPointSlots + 1) * kLightPointBytes;
constexpr uint32_t kLightReadBit = 1u << 3;   // graphics DebugCapture (LIGHT_READ_BIT)
constexpr uint32_t kGroundGlowBit = 1u << 4;  // graphics DebugCapture (GROUND_GLOW_BIT)
// (The read bit is set for one rendered frame, g_glow_read_frame: from one cloud dispatch to the next the list is
// drawn once, whole. Presents don't bound a pass: with frame generation ~3 pass while a frame is drawn.)
static_assert(kGlowRegion == kLightPointRegion + kGlowReadbackBytes && kGlowRegion + kGlowBytes <= kDebugBufferSize &&
              glow_map::kRecordWords * 4 == kLightPointBytes);
// The glow along the views, on a lattice (developers; shaders/src/glow_lattice.hlsl, patch_dxil.py GLOW_LAT_*): our
// own compute shader, dispatched right after the cloud renderer (glow_lattice_after) while a map is uploaded and
// C54 isn't 0; the merge reads it instead of walking each pixel's view through the map. 160 x 90 nodes of 49 depths,
// 16 bytes each, after a header of 64; a thread a node, groups of 8 x 8. Captures: <id>_glow_lattice.bin.
constexpr uint32_t kGlowLatticeRegion = 0x2800000, kGlowLatticeBytes = 64 + 160 * 90 * 49 * 16;
constexpr uint32_t kGlowLatticeGroupsX = 160 / 8, kGlowLatticeGroupsY = (90 + 7) / 8;
static_assert(kGlowRegion + kGlowBytes <= kGlowLatticeRegion && kGlowLatticeRegion + kGlowLatticeBytes <= kDebugBufferSize);
// The fog profile's cells resolved for the merge's aircraft lights (developers; patch_dxil.py FOG_RES_*): the same
// pass writes them right behind the lattice, also without a map while the aircraft's lights are on, unless C56 is 0.
constexpr uint32_t kFogResolvedRegion = kGlowLatticeRegion + kGlowLatticeBytes, kFogResolvedBytes = 16 + 160 * 90 * 16;
constexpr uint32_t kFogResolvedBit = 1u << 5;  // graphics DebugCapture (FOG_RES_BIT)
static_assert(kFogResolvedRegion == 0x32C4440 && kFogResolvedRegion + kFogResolvedBytes <= kDebugBufferSize);
constexpr uint32_t kLampsOnBit = 1u << 10;    // compute DebugCapture (LAMPS_ON_BIT)
constexpr uint32_t kOwnLightsBit = 1u << 14;  // graphics DebugCapture (OWN_LIGHTS_BIT)
// The clouds' fill-in (patch_dxil.py CLOUD_FILL_BIT): C46 bit 1 (the default 1) with Mod Clouds on (C0 > 0),
// ph_volumetric_clouds_reproject keeps far clouds clamped to the fresh samples, like near ones: MSFS lets last frame's
// image through unchecked beyond a few km, so a far cloud coming into view builds up as a lattice of dots for 16
// frames and more (2 Dec, captures 1270-1272); and it clamps premultiplied. 0 = MSFS's fill-in. Developers
// (Developer=1): bit 4 tints each pixel by the way it was filled (CLOUD_FILL_VIEW_BIT: white the fresh sample, red
// the upsample, green the clamped history, blue the released, magenta the fallback, yellow the history without an
// upsample).
constexpr uint32_t kCloudFillBit = 1u << 8;       // graphics DebugCapture (CLOUD_FILL_BIT)
constexpr uint32_t kCloudFillViewBit = 1u << 15;  // graphics DebugCapture (CLOUD_FILL_VIEW_BIT)
std::atomic<uint32_t> g_cloud_fill{kCloudFillBit};
constexpr unsigned kCloudFillKey = 46;            // C46
std::atomic<float> g_cloud_fill_setting{1.0f};    // C46 as set (the app's switch "Fix pixelated clouds issue")
// The clouds' density (notes/cloud-density.md): C47, the app's "Cloud density", 1 = real clouds, up to
// kCloudDensityMax; below 1 each cloud's outer shell at the sim's density, the thickest at 0 (patch_dxil.py
// RIM_SHELL_MAX), real inside it. It reaches the shaders in C16's slot (until 12 Dec Solid clouds), at least
// kCloudDensityLeast: the shaders take <= 0 as off, the sim's clouds, which only the hotkey gives (since 14 Dec; the
// setting's 0 was off until then); the day's temperature factor (weather::cloud_water_factor) in C33's (until 12 Dec
// Visibility inside clouds); tunables.ini's C16 and C33 go no further.
constexpr unsigned kCloudDensityKey = 47;         // C47
// The lights' steps are kept as steady as a tower keeps them, and as bright as the visibility asks (the user, 17
// Dec): a higher step after a minute of it asked for (a controller takes his time too, and a pilot who needs
// more asks: the app's steps), a lower one only once nothing higher has been asked for a good while.
constexpr float kLightVisSeconds = 20.0f;         // the visibility for the steps: followed over this long
constexpr float kLightStepUpSeconds = 60.0f;      // a higher step: once asked for this long without a break
constexpr float kLightStepDownSeconds = 300.0f;   // a lower one: this long, and then the highest asked for in it
constexpr unsigned kLightModeKey = 60;            // C60 (the app's Airport light brightness; g_light_mode)
constexpr unsigned kLightFogKey = 64;             // C64 (the app's Airport lights in fog; g_light_fog)
constexpr float kCloudDensityMax = 3.0f;          // (patch_dxil.py DENSITY_MAX)
constexpr float kCloudDensityLeast = 1.0e-4f;     // (a shell of RIM_SHELL_MAX (1 - 1e-4): the thickest)
std::atomic<float> g_cloud_density{1.0f};
// The tracer and the airframe in their light (patch_dxil.py LAMP_SHADOW_*, shaders/src/lamp_shadows.hlsl): right after
// ch_deferred_shadows, with MSFS's TLAS bound there, the add-on dispatches its own compute shader on the same root
// signature, one group per lamp; it picks the lamps, probes the airframe about each and writes each lamp's shadow map
// here for the clouds' merge (<id>_lamp_shadows.bin in captures, tools/lamp_shadow_view.py): 48 x 48 texels of a word
// a map (1 Dec: on the beams' axes, soft; 49 x 49 footprints of two words until then).
constexpr uint32_t kLampShadowRegion = 0x1261000, kLampShadowBytes = 256 + 32 * 48 * 48 * 4;
static_assert(kLampRegion + kLampBytes <= kLampShadowRegion && kLampShadowRegion + kLampShadowBytes <= 0x1300000);
// ... each map in the frame of the scene's part its lamp sits on (patch_dxil.py LAMP_FRAME_*: it turns and banks with
// the aircraft), the frames after the lamps' records, 32 bytes a lamp (<id>_lamp_frames.f32 in captures); the tracer's
// table's stamp carries kLampStampBit (LAMP_STAMP_BIT: this layout; 0x40000 on 30 Nov).
constexpr uint32_t kLampFrameRegion = kLampRegion + kLampBytes, kLampFrameBytes = 32 * 32;
static_assert(kLampFrameRegion + kLampFrameBytes <= kLampShadowRegion);
constexpr uint32_t kLampStampBit = 0x80000;
constexpr uint32_t kLampShadowGroups = 32;
// The mod's own lights need the TLAS (the user, 25 Nov: without Raytraced Shadows the sim's own beams): they run
// while a TLAS was built within this many frames, else the sim's beams draw as stock.
constexpr uint64_t kOwnLightsTlasFrames = 30;

// Registers the radar replacement dumps into region C, if it is installed.
// Rows 16-19 are uint4 texture sizes.
const char *const kRadarRegisterNames[kRadarRegisters] = {
    "User[0]      beam frame row 0, max-azimuth edge (.w antenna x)",
    "User[1]      beam frame row 1, max-azimuth edge (.w antenna y)",
    "User[2]      beam frame row 2, max-azimuth edge (.w antenna z)",
    "User[3]      (not read by the radar)",
    "User[4]      beam frame row 0, min-azimuth edge",
    "User[5]      beam frame row 1, min-azimuth edge",
    "User[6]      beam frame row 2, min-azimuth edge",
    "User[7]      (not read by the radar)",
    "User[8]      .xy volume centre, .z volume scale (m), .w display range (m)",
    "User[9]      .w world y -> altitude offset (m)",
    "User[10]     .xy sector azimuth limits (rad), .w > 0: black outside",
    "User[11]     .xy rain rate (mm/h) -> colour u: scale, bias",
    "Global[51]   .w volume scale as the cloud renderer sees it (m)",
    "Global[52]   .xy volume centre as the cloud renderer sees it (m)",
    "Global[92]   terrain map: .xy origin (m), .z 1/extent",
    "Global[117]  .y world origin altitude offset (m)",
    "t0 volume    width, height, depth, mips",
    "t1 terrain   width, height, mips",
    "t2 colours   width, height, mips",
    "t3 noise     width, height, layers, mips",
    "antenna      rain here (mm/h), column max (mm/h), altitude (m), terrain (m)",
    "antenna      volume coords u, v, w; display width (px)",
};

// Registers dumped by ch_camera_volume (ModDumpCamera in mod_common.hlsli).
const char *const kCameraRegisterNames[16] = {
    "Global[10]   .y = aerial-perspective range (m)",
    "Global[51]   .w = cloud-shadow volume radius (m)",
    "Global[52]   .xy = cloud-shadow volume centre (m)",
    "Global[56]   .z = cloud-shadow volume altitude offset",
    "Global[92]   cloud-layer map: .xy origin (m), .z 1/extent",
    "Global[94]   .z = light-pollution depth scale",
    "Global[117]  .y = world origin altitude offset (m)",
    "Global[132]  camera position (m)",
    "Global[134]  view rotation row 0",
    "Global[135]  view rotation row 1",
    "Global[136]  view rotation row 2",
    "Global[174]  inverse projection row 0",
    "Global[175]  inverse projection row 1",
    "Global[176]  inverse projection row 2",
    "Global[177]  inverse projection row 3",
    "User[1]      1 / camera-volume size",
};

// Our labels for the StructSkyAtmosphereConstant_Z components; '?' marks a guess.
const char *const kSkyAtmosphereNames[13][4] = {
    { "AbsorptionExtinction.r", "AbsorptionExtinction.g", "AbsorptionExtinction.b", "unused" },
    { "RayleighScattering.r", "RayleighScattering.g", "RayleighScattering.b", "MiePhaseG" },
    { "MieScattering.r", "MieScattering.g", "MieScattering.b", "BottomRadius" },
    { "MieExtinction.r", "MieExtinction.g", "MieExtinction.b", "TopRadius" },
    { "c4.x (MieAbsorption?)", "c4.y", "c4.z", "MieDensityExpScale" },
    { "GroundAlbedo.r?", "GroundAlbedo.g?", "GroundAlbedo.b?", "RayleighDensityExpScale" },
    { "Ozone0.LayerWidth", "Ozone0.Constant", "Ozone0.Linear", "c6.w (MultiScatteringFactor?)" },
    { "Ozone1.Constant", "Ozone1.Linear", "c7.z", "c7.w" },
    { "AtmosphereHeight", "BottomRadius^2", "TopRadius^2", "HorizonDistanceMax" },
    { "SkyViewFrameX.x", "SkyViewFrameX.y", "SkyViewFrameX.z", "unused" },
    { "SkyViewFrameY.x", "SkyViewFrameY.y", "SkyViewFrameY.z", "unused" },
    { "SkyViewFrameZ.x", "SkyViewFrameZ.y", "SkyViewFrameZ.z", "unused" },
    { "CameraVolumeJitter.x", "CameraVolumeJitter.y", "c12.z", "c12.w" },
};

// While a capture is armed, every replaced dispatch gets DebugCapture=1 and
// the capture id as its stamp, so a pass that only runs occasionally is
// caught whenever it next runs. The present thread copies the debug buffer to
// the readback buffer every few frames until the readback carries the stamp.
enum class Capture { idle, armed };
constexpr uint64_t kCaptureLatencyFrames = 4;   // frames between a copy and reading it
constexpr uint64_t kCaptureTimeoutFrames = 1800;
constexpr uint64_t kDispatchRateFrames = 900;   // window for dispatch_rates.log

// Retired replacement pipelines (F10) may still be in flight on the GPU, in
// command lists the game recorded before the swap and the GPU has yet to run:
// kept for both this many presents and seconds (with frame generation each
// rendered frame is presented twice, so presents alone are a short margin).
constexpr uint64_t kGraveyardFrames = 600;
constexpr auto kGraveyardTime = std::chrono::seconds(10);

// A compute pipeline (all are tracked, for logging) or a graphics pipeline
// whose pixel shader has a replacement or is watched (only those are tracked).
struct TrackedPipeline
{
    uint32_t crc = 0;  // compute or pixel shader
    pipeline_layout layout = {};
    std::string entry;
    bool graphics = false;
    bool watched = false;
    bool radar = false;  // the replica dumps the radar capture region
    uint32_t fog_mode = 0;  // kForwardFogEntries: the fog for its blending (forward_fog_mode), 0 = not replaced
    uint32_t mod_param = UINT32_MAX;  // first injected root parameter, if any
    uint32_t cloud_param = UINT32_MAX;  // injected cloud constants (compute only)
    uint32_t tlas_param = UINT32_MAX;   // injected root SRV for MSFS's TLAS (compute only)
    pipeline replacement = {};
    uint32_t shader_index = UINT32_MAX;  // the replacement's shader in g_mod_shaders_ran
    device *dev = nullptr;  // the game's pipeline and its replacement belong to it
    // While an A/B test runs (developer installs, ab_test.h): its sides' pipelines, A's (none: the replacement)
    // and B's. Only pipelines with a B take part.
    std::array<pipeline, 2> ab = {};
    // The cloud renderer's other sets' (make_set_pipelines, by kCloudSetDirs' index; [0] unused: the replacement is
    // the plain set's): bound instead of the replacement while their rare features are on (wanted_cloud_set).
    std::array<pipeline, 4> sets = {};
    uint8_t set_files = 0;  // bit s: set s has a shader for it (g_set_files)
    int pass = -1;  // the performance report's pass (perf::pass_of), timed on its own while measuring
    // ch_deferred_shadows': the aircraft lights' shadow maps' tracer on its root signature (dispatched after it)
    pipeline lamp_shadows = {};
    // ch_volumetric_clouds_render's (developers): the airport glow's lattice on its root signature (dispatched after it)
    pipeline glow_lattice = {};
};

struct LayoutParam
{
    pipeline_layout_param_type type = pipeline_layout_param_type::push_descriptors;
    constant_range constants = {};
    std::vector<descriptor_range> ranges;
};

// A dispatch of one of the performance report's passes on a list: its pass and its timestamps (g_frame_timer_next
// counts), right before and after it (pass_timed_dispatch).
struct PassStamp
{
    int pass;
    uint64_t begin, end;
};

struct __declspec(uuid("7c1f3d52-9a4e-4f0b-8e2d-5b6a1c9d0e47")) CommandListState
{
    pipeline compute = {};
    pipeline compute_bound = {};  // ... and what is bound for it (its replacement, the full set's, an A/B side)
    bool tlas_bound = false;      // push_mod_args bound MSFS's TLAS for the compute pipeline's dispatches
    pipeline graphics = {};  // only when it is a tracked graphics pipeline
    pipeline graphics_any = {};  // any graphics pipeline with a pixel shader, for the capture's draw log
    bool beam = false;           // ... and it's the sim's light beams (GraphicsShader::beam)
    uint32_t draw_index = 0;     // the draw log's draws on this list
    float viewport_width = 0.0f, viewport_height = 0.0f;  // first viewport, for draw logs
    bool timeable = false;          // a direct or compute list of the game's device (kept over resets)
    std::vector<uint32_t> timers;   // its timestamps since the reset, resolved at the close
    // the performance report's timestamps at its start and its close (g_frame_timer_next counts), or none;
    // pending: reset while measuring, the start comes with its first command (start_frame_timing)
    uint64_t frame_begin = UINT64_MAX, frame_end = UINT64_MAX;
    bool frame_pending = false;
    // ... and around its dispatches of the report's passes: the bound compute pipeline's pass (-1: none)
    int pass = -1;
    std::vector<PassStamp> passes;
    // the A/B test's: the side of the compute pipeline bound (-1: not in the test), the test's frame it was
    // bound in, its shader; and the list's A/B timestamps, resolved at its close
    int ab_side = -1;
    uint64_t ab_frame = 0;
    uint32_t ab_crc = 0;
    std::vector<uint32_t> ab_timers;
};

// Every graphics pipeline's pixel shader and how it writes its targets
// (graphics.tsv), not only the tracked ones: for the capture's draw log.
struct GraphicsShader
{
    uint32_t crc = 0;
    std::string entry;
    std::string blend;  // RT0's and RT1's blending and the depth test (describe_output)
    bool beam = false;  // the sim's light beams (kBeamEntries): see there
};

// The sim's light beams (landing lights' cones in fog and cloud; additive, drawn before the clouds' merge). The mod's
// own aircraft lights in cloud replace them while own_lights_active(): C39 (the app's switch "Aircraft lights in
// cloud", off by default; notes/aircraft-lights.md) with Mod Clouds on, and MSFS's TLAS (Raytraced Shadows): 0 = the
// sim's beams as they are. cs_ApplyLights copies the lamps
// (compute kLampsOnBit), the cloud renderer records its fog profile (the same bit), lamp_shadows.hlsl traces their
// shadow maps after ch_deferred_shadows, the clouds' merge lights that fog (graphics kOwnLightsBit).
// The beams themselves: their patched shaders (patch_dxil.py patch_beam_own) leave out, light by light, what the mod
// stands in for (near exterior lights; farther ones, ortho lights and the rest draw as stock). A beam pipeline without
// its patched shader (a variant the installer couldn't patch) has every draw skipped while the mod's lights run,
// as all of them were until 28 Nov: no beam, never two.
constexpr const char *kBeamEntries[] = {"ph_deferred_omni_volumetric_spot", "ph_deferred_omni_volumetric_disk",
                                        "ph_deferred_omni_volumetric_point"};
std::atomic<bool> g_own_lights{false};  // C39 > 0 and Mod Clouds on (C0 > 0): own_lights_bits
// C39 as set: the app shows it and sends it. Presets leave it out (known_tunable): whether it can run depends on the
// PC (Raytraced Shadows), not on a look.
constexpr unsigned kOwnLightsKey = 39;  // C39
std::atomic<float> g_own_lights_setting{0.0f};
// ... their beams narrowed in the fog (patch_dxil.py LAMP_BEAM_FLOAT): C41, each spot's angles divided by it (1 = the
// aircraft's own cone; the sim's cones are broad, for lighting the ground). Its square goes to CloudParams float
// kLampBeamFloat, a spare one after the cloud constants; the lamps' copy reads it.
std::atomic<float> g_lamp_beam{4.0f};
constexpr uint32_t kLampBeamFloat = 159;
// ... and their glow's strength (patch_dxil.py LAMP_GLOW_FLOAT): C42, the copy passes it to the merge
std::atomic<float> g_lamp_glow{1.0f};  // (1: as Monte Carlo has it)
constexpr uint32_t kLampGlowFloat = 158;
// ... and the cloud's wisps in their beams (patch_dxil.py LAMP_TEX_FLOAT): C44, their strength (0 = smooth beams,
// at most 1), CloudParams float kLampTexFloat (the cloud ambient's row)
std::atomic<float> g_lamp_tex{0.7f};
constexpr uint32_t kLampTexFloat = 161;
static_assert(cloud_constants::kTunables + cloud_constants::kCount <= kLampGlowFloat && kLampGlowFloat < kLampBeamFloat &&
              kLampBeamFloat < cloud_constants::kCbufferBytes / 4);
// The clouds' sky light (patch_dxil.py AMBIENT_FLOAT): C43 scales the cloud renderer's ambient (1 = MSFS's, 0 = none;
// with Mod Clouds on). Written as 1 - C43 into CloudParams float kCloudAmbientFloat, the row after the lamps' floats,
// so the slot's default 0 is stock.
std::atomic<float> g_cloud_ambient{1.0f};
constexpr uint32_t kCloudAmbientFloat = 160;
static_assert(kLampTexFloat > kCloudAmbientFloat && kLampTexFloat < cloud_constants::kCbufferBytes / 4);
static_assert(cloud_constants::kTunables + cloud_constants::kCount <= kCloudAmbientFloat &&
              kCloudAmbientFloat < cloud_constants::kCbufferBytes / 4 && kCloudAmbientFloat != kLampGlowFloat &&
              kCloudAmbientFloat != kLampBeamFloat);
// Solid edges (patch_dxil.py SOLID_EDGE_FLOAT): C45, the depth (MSFS's units, about metres) over which Solid clouds
// fade in from a cloud's surface, at least a march step; 0 = solid to the edge; 150 by default (2 Dec: no grain at
// the rims, about 9% on the cloud pass). CloudParams float kSolidEdgeFloat, its default 0 (an add-on that doesn't
// write it) solid to the edge.
std::atomic<float> g_solid_edge{150.0f};
constexpr uint32_t kSolidEdgeFloat = 162;
constexpr unsigned kSolidEdgeKey = 45;  // C45
static_assert(cloud_constants::kTunables + cloud_constants::kCount <= kSolidEdgeFloat &&
              kSolidEdgeFloat < cloud_constants::kCbufferBytes / 4 && kSolidEdgeFloat != kLampGlowFloat &&
              kSolidEdgeFloat != kLampBeamFloat && kSolidEdgeFloat != kLampTexFloat &&
              kSolidEdgeFloat != kCloudAmbientFloat);
// The shadow maps' tracer (lamp_shadows.cso, or lamp_shadows_space<n>.cso for another register space), read at init
// and on reload; a pipeline of it per ch_deferred_shadows pipeline (TrackedPipeline::lamp_shadows).
std::vector<uint8_t> g_lamp_shadow_code;  // guarded by g_mutex
// The airport glow's lattice (glow_lattice.cso, or glow_lattice_space<n>.cso), read at init and on reload by developer
// installs; a pipeline of it per ch_volumetric_clouds_render pipeline (TrackedPipeline::glow_lattice).
std::vector<uint8_t> g_glow_lattice_code;  // guarded by g_mutex
// C40 > 0 (developers): compute DebugCapture bit 11. No shader reads it since 14 Dec (until 13 Dec the in-cloud fog
// as it was before 24 Nov, for comparison; then, for a day, a probe of MSFS's depth into a cloud).
constexpr uint32_t kNearFogOldBit = 1u << 11;
std::atomic<bool> g_old_fog{false};
// C40 < 0 (developers): the in-cloud fog without its field (as on 24 Nov), to compare and to measure.
std::atomic<bool> g_fog_field_off{false};

std::shared_mutex g_mutex;  // guards the containers below
std::unordered_map<uint32_t, std::string> g_names;                  // crc -> entry
std::unordered_map<uint32_t, std::vector<uint8_t>> g_replacements;  // crc -> DXIL
// The forward pass's replacements (thousands, ~100 MB): read when a pipeline needs one.
std::unordered_map<uint32_t, fs::path> g_lazy_replacements;         // crc -> file
std::unordered_map<uint64_t, TrackedPipeline> g_pipelines;          // pipeline -> info
std::unordered_map<uint64_t, GraphicsShader> g_graphics;            // graphics pipeline -> pixel shader
std::unordered_map<uint64_t, uint32_t> g_compute_shaders;           // compute pipeline -> shader crc (draw log)
std::unordered_map<uint32_t, uint32_t> g_shader_indices;            // a replaced shader's crc -> its index
std::unordered_map<uint64_t, std::vector<LayoutParam>> g_layouts;   // layout -> params
std::unordered_map<uint64_t, uint32_t> g_injected;                  // layout -> first mod param
std::unordered_map<uint64_t, uint32_t> g_cloud_injected;            // layout -> cloud constants param
std::unordered_map<uint64_t, uint32_t> g_tlas_injected;             // layout -> TLAS root SRV param

// The mod's shaders that ran while a performance report measured with the mod on (perf::Measurement
// mod_shaders): whether the mod did anything in that view. Each replaced shader's bit (by its index in
// g_shader_indices) and every bind of a replacement, counted on the threads that record while
// g_counting_mod_shaders; the present thread clears them when a measurement starts and reads them each frame.
constexpr uint32_t kModShaderBits = 16384;
std::array<std::atomic<uint64_t>, kModShaderBits / 64> g_mod_shaders_ran{};
std::atomic<uint64_t> g_mod_shader_runs{0};
std::atomic<bool> g_counting_mod_shaders{false};

// A replaced shader's index for g_mod_shaders_ran (the caller holds g_mutex exclusively).
uint32_t shader_index_locked(uint32_t crc)
{
    return g_shader_indices.try_emplace(crc, uint32_t(g_shader_indices.size())).first->second;
}

// MSFS's latest top-level acceleration structure (Raytraced Shadows/Reflections):
// its GPU address and the frame it was built in. Bound for ch_deferred_shadows
// (the aircraft's shadow on clouds) only if built within kTlasFreshFrames, so a
// structure freed after RT is switched off is never bound.
std::atomic<uint64_t> g_tlas_va{0};
std::atomic<uint64_t> g_tlas_frame{0};
constexpr uint64_t kTlasFreshFrames = 2;
// ... and when, on the steady clock (ms): the app's state says whether MSFS builds one (rayTracing, the switch
// "Aircraft lights in cloud" greyed out without), by time, so a hitch doesn't flicker it.
std::atomic<int64_t> g_tlas_time_ms{0};
constexpr int64_t kRayTracingShownMs = 3000;
int64_t steady_ms()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::steady_clock::now().time_since_epoch()).count();
}
struct Retired
{
    device *dev;
    pipeline pipe;
    uint64_t frame;
    std::chrono::steady_clock::time_point time;
};
std::vector<Retired> g_graveyard;
std::array<float, kTunableCount> g_tunables = {};            // tunables.ini
std::array<float, kTunableCount> g_effective_tunables = {};  // with the weather feed blended in (T13)
std::array<float, kTunableCount> g_radar_tunables = {};      // tunables.ini R0..R13
std::array<float, kTunableCount> g_effective_radar_tunables = {};  // pushed on radar draws: R4 = 0 -> METAR freezing level
std::array<float, kCloudTunableCount> g_cloud_tunables = {};       // tunables.ini C0..C35
std::array<float, kCloudTunableCount> g_effective_cloud_tunables = {};  // pushed: C13-C15 = the aircraft (SimConnect)
// C32 <= 0: no thunderstorm cells (DebugCapture bit 8 to the cloud generator)
std::atomic<bool> g_storms_off{true};
std::atomic<bool> g_cloud_tilt_view{false};  // T17 > 0 (developers): DebugCapture bit 14, patch_dxil.py DEBUG_CLOUD_TILT
std::atomic<float> g_cloud_plane_light{0.0f};  // C36 (0..1, the app's Sun-facing cloud sides): pushed as C35's slot, patch_dxil.py PLANE_*
// The cloud renderer's sets (<DataPath>/shaders/<kCloudSetDirs>, patch_dxil.py CLOUD_SETS): the replacements (shaders/
// itself, the plain set) without the features few use that slow the cloud pass by their mere presence, even while
// off; the other sets with them: bit kSidesSet the tilt patch (C36, the tilt view: sides_wanted), bit kLightsSet the
// aircraft lights' fog profile (lights_wanted; 2.5-3 % of the cloud pass on an RTX 5080 with the lights off, 4 Dec).
// While one is on, its set's pipelines run instead (wanted_cloud_set), made in the background the first time
// (make_set_pipelines).
constexpr const char *kCloudSetDirs[4] = {"", "sides", "lights", "full"};
constexpr unsigned kSidesSet = 1, kLightsSet = 2;
std::array<std::unordered_map<uint32_t, fs::path>, 4> g_set_files;  // by crc ([0] unused; g_mutex)
// The pipelines bound while a rare feature was on, without their set's yet, as (pipeline, set): made next (only
// those in use).
std::mutex g_set_needed_mutex;
std::set<std::pair<uint64_t, unsigned>> g_set_needed;  // (g_set_needed_mutex)
std::atomic<bool> g_set_stale{false};  // g_set_needed has some
std::atomic<bool> g_set_busy{false};   // the background thread is making them
std::mutex g_set_thread_mutex;
std::thread g_set_thread;  // (g_set_thread_mutex)
// The cloud renderer's latest run: its frame (present count), and whether its set has the lights' fog profile. The
// lights run only while it does (own_lights_active), not while their set's pipelines are still being made (the merge
// would light no fog, the sim's beams already cut). Not a distance in presents: frame generation presents 2 to 4
// frames a rendered one (3 on an RTX 5080 with MFG, 5 Dec: a limit of 2 kept the lights off while the sim was in
// front); kLightsSetFrames only ends it if the cloud pass stops running.
std::atomic<uint64_t> g_cloud_set_frame{0};
std::atomic<bool> g_cloud_set_lights{false};
constexpr uint64_t kLightsSetFrames = 30;  // (as kOwnLightsTlasFrames)

bool sides_wanted()
{
    return g_cloud_plane_light.load(std::memory_order_relaxed) > 0.0f ||
           g_cloud_tilt_view.load(std::memory_order_relaxed);
}
// Varied cloud tops, C37 (tunables.ini only): 0 MSFS's, 1 gentle tops (DebugCapture bit 15), 2 also rising air at full
// strength (C30's slot -1), the default; patch_dxil.py TOP_*. (experiment/cloud-detail: more states, C38, Ctrl+Shift+F7)
std::atomic<int> g_cloud_tops{2};
std::atomic<bool> g_fog_tint{false};  // C35 > 0: DebugCapture bit 13 on graphics draws
std::atomic<bool> g_forward_fog_off{false};  // C35 < 0: no fog on the forward pass (bits 10-12 left 0)
// The hotkeys (hotkeys.h): <DataPath>/hotkeys.ini, changed from the EFB app's Hotkeys tab. Present thread.
// A developer's install (ReShade.ini [ATMOSPHEREMOD] Developer=1, set by tools/deploy.py, never by the
// installer): the development hotkeys (hotkeys.h kDeveloperOnly), the weather holding in a pause
// (weather_feed.h), for measuring, and the automatic capture at the start (g_auto_capture).
bool g_developer = false;
// C46's bits as the fill-in's graphics flags: 1 the fix (with Mod Clouds on, C0 > 0); 4 the view, developers' only.
uint32_t cloud_fill_bits(float c46, float c0)
{
    const int v = c46 > 0.0f ? int(c46 + 0.5f) : 0;
    return (v & 1 && c0 > 0.0f ? kCloudFillBit : 0) | (g_developer && (v & 4) ? kCloudFillViewBit : 0);
}
// C39 as the lights' switch: on with Mod Clouds on (Mod Clouds off is the sim's clouds, exactly).
bool own_lights_bits(float c39, float c0)
{
    return c39 > 0.0f && c0 > 0.0f;
}
hotkeys::Keys g_hotkeys = hotkeys::defaults();
hotkeys::Learner g_hotkey_learner;
// The frame recorder (recorder.h; developers: the hotkey "record"). Present thread.
recorder::Recorder g_recorder;
// The sim's rendered frames so far (ch_volumetric_clouds_render's dispatches: one a rendered frame, 0.33 a present
// with frame generation): a recording tells the rendered presents from the generated ones by them.
std::atomic<uint64_t> g_rendered_frames{0};
hotkeys::GlassFix g_glass_fix;
std::vector<hotkeys::Other> g_other_hotkeys;  // Glass Cockpit DLSS Fix's, while it's loaded
// The clouds' density off for now (its hotkey, or the app): C16's slot reaches the shaders as 0 (the sim's clouds).
// Not saved: on at every start.
std::atomic<bool> g_cloud_fog_off{false};
constexpr float kFallbackFreezingLevel = 3000.0f;  // m, R4 = 0 before the first METAR
// Ozone for the fitted sky colours (T8): T14 (tunables.ini only; the shaders
// get the scale) > 0 fixes the column in DU, 0 takes the climatology at the
// aircraft. The shaders scale their 300 DU fit by column / 300 (ModParams.extra[1]).
float g_ozone_setting = 0.0f;
std::atomic<float> g_ozone_scale{1.0f};
// The haze field: T15 (tunables.ini only, on unless 0) has the weather feed
// write the stations' haze into the station table, and g_haze_rows says the
// table on the GPU has them: the patched atmosphere passes then read them
// (DebugCapture bit 9, push_mod_args).
constexpr uint32_t kHazeFieldBit = 512;
std::atomic<bool> g_haze_rows{false};

std::mutex g_seen_mutex;  // guards the log-once sets below
std::unordered_set<uint32_t> g_seen_shaders;
std::unordered_set<std::string> g_seen_dispatches;
std::unordered_set<std::string> g_seen_textures;

std::mutex g_log_mutex;
std::ofstream g_pipeline_log;  // pipelines.tsv
std::ofstream g_dispatch_log;  // dispatches.tsv
std::ofstream g_layout_log;    // layouts.txt
std::ofstream g_event_log;     // events.log
std::ofstream g_rootsig_log;   // rootsigs.log: every root signature the game creates
std::ofstream g_create_log;    // compute_creates.tsv: every compute pipeline creation attempt
std::ofstream g_texture_log;   // textures3d.tsv: each distinct 3D texture the game creates
std::ofstream g_graphics_log;  // graphics.tsv: every graphics pipeline's pixel shader and output state

// Debug buffer, its root UAV view, and the CPU readback copy.
resource g_debug_buffer = {};
resource_view g_debug_view = {};
resource g_readback = {};
screen_shot::Grabber g_screen_grabber;  // a capture's screenshot: the back buffer copied with each g_readback copy
resource g_anchor_upload = {};  // kAnchorUploadSlots station tables, upload heap
resource g_glow_upload = {};    // the airport glow map on its way to kGlowRegion
resource g_glow_readback = {};  // the light points' region, read back
resource g_fog_readback = {};   // the fog record (kFogRegion), read back for the airport lights' steps
std::atomic<float> g_glow_strength{0.0f};      // C49 (developers): 0 off
std::atomic<float> g_glow_lamps{1.0f};         // C53 (developers): the lamps' share in the glow map, 0 without them
std::atomic<uint64_t> g_glow_read_frame{~0ull};  // the rendered frame (g_rendered_frames) whose airport lights are read
std::atomic<bool> g_glow_on{false};            // a map is uploaded
std::atomic<bool> g_glow_lattice{true};        // C54 (developers): 0 = no lattice, the merge walks each view itself
std::atomic<bool> g_fog_resolved{true};        // C56 (developers): 0 = the merge resolves the fog profile's cells itself
resource g_aureole_upload = {};                // the aureoles' settings on their way to kLightAureole
std::atomic<float> g_aureole_strength{0.0f};   // C50 (developers): 0 off
std::atomic<float> g_aureole_width{1.5f};      // C51: the forward peak's width in clear air's limit, degrees
std::atomic<float> g_aureole_reach{4.0f};      // C52: how far around a light its quad reaches in fog, degrees
// C57, C58, C59 (developers, 17 Dec): the airport list's lights' levels, factors on the sim's one brightness (real
// ones are set in steps; to find the steps' look), by class (glow_map.h light_class): the runway's strong lights,
// the taxiways' and the other weak ones, the PAPIs. The floats at kLightLevel: the lights' vertex shader scales the
// sprite's colour (the aureole and the quad follow); the glow map's airport lights are built with them.
std::atomic<float> g_light_levels[glow_map::kClasses] = {1.0f, 1.0f, 1.0f};
// The lights' steps by themselves (developers; update_light_steps): C60 = 1 sets each class's step as a tower would,
// by day or night and the visibility (FAA JO 7110.65 3-4: TBL 3-4-8 runway lights, 3-4-12 taxiway lights, 3-4-4 PAPI),
// a level of C61 ^ (the step - C62) each, times C57-C59. C61: a step's factor (the real lamps' is about 5; a screen
// holds less), C62: the step the sim's own brightness stands for at night. By day times C63 (the sim's lights are
// set for the night: by day in fog they are all but gone; 17 Dec, captures 1656-1658: 5 faint, 10 there, 25 right
// for step 5), coming in from the sun at the horizon to kLightDayFull up, and at most kLightDayMax (the user: more and the
// approach lights' glow is too strong).
// C60, the app's Airport light brightness: 0 the sim's own lights, 1 the steps by themselves, 2-6 the steps 1-5 held
// for every class (by day with the day's boost too). Under a step of C62 a step's factor is kLightStepDown (17 Dec,
// capture 1677: a clear night's runway lights at 0.2 were fainter than the taxiway's; the user: 0.5 looks better).
std::atomic<int> g_light_mode{0};
// C64, the app's Airport lights in fog: off, no glow (no reads of the lights, no map, nothing gathered on the
// lattice, the fog pass's read off with its bit) and no aureoles (strength 0: the sim's quads, nothing added).
std::atomic<bool> g_light_fog{true};
constexpr float kLightStepDown = 1.4142f;
std::atomic<float> g_light_step_factor{2.236f}, g_light_step_ref{3.0f}, g_light_day_boost{5.0f};
constexpr float kLightDayMax = 25.0f, kLightDayFull = 2.0f;
std::atomic<float> g_light_now[glow_map::kClasses] = {1.0f, 1.0f, 1.0f};  // the levels in use (the present thread's)
std::atomic<float> g_fog_sigma_read{0.0f};  // the fog's extinction at the camera (1/m), read_fog_for_lights' last
device *g_debug_device = nullptr;  // the debug resources belong to it (the game's device)
// The cloud tunables' ring (upload heap, mapped while it exists) and the GPU address of the slot written last:
// 0 until the first write, and then compute replacements stay unbound (their shaders would read an unset CBV).
resource g_cloud_settings = {};
device *g_cloud_settings_device = nullptr;
uint8_t *g_cloud_settings_mapped = nullptr;
uint64_t g_cloud_settings_base = 0;
std::atomic<uint64_t> g_cloud_settings_va{0};
uint64_t g_cloud_settings_writes = 0;  // (present thread)
std::array<float, kCloudTunableCount> g_cloud_settings_written = {};
float g_cloud_settings_beam = 0.0f;  // (kLampBeamFloat's C41 as last written)
float g_cloud_settings_glow = 0.0f;  // (kLampGlowFloat's C42 as last written)
float g_cloud_settings_tex = 0.0f;   // (kLampTexFloat's C44 as last written)
float g_cloud_settings_ambient = 1.0f;  // (kCloudAmbientFloat's C43 as last written)
float g_cloud_settings_edge = 0.0f;     // (kSolidEdgeFloat's C45 as last written)
std::array<uint8_t, weather::kAnchorTableBytes> g_anchor_uploaded = {};
uint64_t g_anchor_uploaded_at = 0;
uint32_t g_anchor_uploads = 0;

std::atomic<Capture> g_capture{Capture::idle};
std::atomic<uint32_t> g_capture_stamp{0};      // capture id, stamped into ModParams.frame
std::atomic<uint32_t> g_capture_dispatches{0}; // replaced dispatches issued while armed
std::atomic<bool> g_auto_capture{false};       // first replaced dispatch triggers a capture (Developer=1 only)
std::atomic<bool> g_auto_capture_radar{false}; // so does the first replaced radar draw (Developer=1 only)
std::atomic<bool> g_capture_radar_due{false};  // ... and that capture waits for the radar region
std::atomic<bool> g_auto_capture_due{false};
std::atomic<uint32_t> g_capture_radar_draws{0}; // replaced radar draws issued while armed
uint32_t g_capture_id = 0;                     // present thread only, like the fields below
uint64_t g_capture_armed_at = 0;
bool g_capture_wants_radar = false;  // armed by the radar: wait for its region
uint64_t g_capture_copied_at = 0;
bool g_capture_copy_pending = false;

std::unordered_map<std::string, uint64_t> g_dispatch_counts;  // guarded by g_seen_mutex
std::vector<std::string> g_capture_order;  // watched passes in order while armed; guarded by g_seen_mutex
// watched pass -> its last thread-group count, y << 32 | x; guarded by g_seen_mutex
std::unordered_map<std::string, uint64_t> g_dispatch_groups;
std::ofstream g_rate_log;  // dispatch_rates.log

std::atomic<bool> g_enabled{true};
std::atomic<uint64_t> g_frame{0};

// The mod's own aircraft lights in cloud are wanted: C39, the debug buffer, and MSFS building its TLAS
// (kOwnLightsTlasFrames). The cloud pass then binds a set with their fog profile (wanted_cloud_set) ...
bool lights_wanted()
{
    return g_own_lights.load(std::memory_order_relaxed) && g_debug_view.handle != 0 &&
           g_tlas_va.load(std::memory_order_relaxed) != 0 &&
           g_frame.load(std::memory_order_relaxed) - g_tlas_frame.load(std::memory_order_relaxed) <= kOwnLightsTlasFrames;
}
// ... and they run once it has (the light list's copy, the tracer, the merge's light, the sim's beams cut).
bool own_lights_active()
{
    const uint64_t ran = g_cloud_set_frame.load(std::memory_order_relaxed);
    return lights_wanted() && g_cloud_set_lights.load(std::memory_order_relaxed) && ran != 0 &&
           g_frame.load(std::memory_order_relaxed) - ran <= kLightsSetFrames;
}
// The cloud renderer's set wanted now: bit kSidesSet, bit kLightsSet (kCloudSetDirs' index; 0 the plain set).
unsigned wanted_cloud_set()
{
    return (sides_wanted() ? kSidesSet : 0u) | (lights_wanted() ? kLightsSet : 0u);
}
// On capture, the draws of the next whole frame, in recording order per
// command list, and the order the command lists ran in: captures/<id>_draws.tsv
// (what the game draws after its clouds, and how it blends it).
std::mutex g_draw_log_mutex;
std::vector<std::string> g_draw_log;
std::atomic<uint64_t> g_draw_log_frame{UINT64_MAX};  // the frame being logged
uint32_t g_draw_log_id = 0;                          // present thread only
constexpr size_t kDrawLogMax = 60000;
// The draw log's GPU time: a timestamp before every draw and dispatch it logs and one
// at each such list's close, resolved at the close (not after each query: that would
// make the GPU wait at every draw). ReShade's readback doesn't wait for the GPU, so
// the log is written kGpuTimerDelayFrames after its frames.
constexpr uint32_t kGpuTimers = 65536;
constexpr uint64_t kGpuTimerDelayFrames = 10;
ID3D12QueryHeap *g_timer_heap = nullptr;  // the game's device (g_debug_device)
resource g_timer_readback = {};
std::atomic<uint32_t> g_timer_next{0};
std::atomic<uint64_t> g_timer_frequency{0};  // the graphics queue's ticks per second
// The performance report's GPU time per frame (perf_report.h): while a measurement
// runs, a timestamp at the start and at the close of each direct or compute list
// of the game's, each resolved at the close into its slot of a ring; at execute
// the list is filed under the frame (g_frame); kFrameTimerDelay frames later,
// when the GPU has run it, the frame's lists give its working time (busy_ms).
constexpr uint32_t kFrameTimers = 32768;
constexpr uint64_t kFrameTimerDelay = 8;
ID3D12QueryHeap *g_frame_timer_heap = nullptr;  // the game's device (g_debug_device)
resource g_frame_timer_readback = {};
std::atomic<bool> g_frame_timing{false};
std::atomic<uint64_t> g_frame_timer_next{0};  // timestamps taken so far; slot = count % kFrameTimers
std::mutex g_frame_timer_mutex;               // guards the maps and the counts
struct TimedList
{
    uint64_t begin, end;          // g_frame_timer_next counts: slot = count % kFrameTimers
    ID3D12CommandQueue *queue;    // where it ran: its timestamps are on that queue's clock
    std::vector<PassStamp> passes;  // its dispatches of the report's passes
};
std::map<uint64_t, std::vector<TimedList>> g_frame_lists;  // frame -> the lists executed in it
std::map<uint64_t, perf::Phase> g_frame_phase;  // frame -> the part of the measurement it was rendered in
void start_frame_timing(command_list *cmd_list);
// What became of the frames, for the log: GPU-timed, or why not.
struct GpuTimingCounts
{
    uint64_t lists = 0, timed = 0, unrun = 0, invalid = 0, overwritten = 0, no_clock = 0;
    uint64_t stamps_at_start = 0, frames_ready = 0, frames_outside = 0;  // (outside: not in a measured part)
    std::map<ID3D12CommandQueue *, uint64_t> queues;  // -> its timestamp frequency
    std::string first;  // the first frame read back, in detail
} g_gpu_counts;
// The A/B test (ab_test.h; developer installs only). The present thread takes its request, notes which of the
// mod's compute pipelines the game binds (scouting), creates the sets' pipelines for those, and turns g_ab_on
// on: then each frame has one side, every pair of frames one of each in a random order (ab_side_now), and
// each dispatch of a pipeline in the test is timed on its own (ab_timed_dispatch). Afterwards it reads the
// times back and writes the result (advance_ab).
constexpr uint32_t kAbTimers = 16384;     // two per timed dispatch
constexpr uint64_t kAbWarmupFrames = 30;  // the test's first frames, not counted (the new pipelines' first use)
constexpr uint64_t kAbPollFrames = 30;    // how often the request file is looked for
constexpr uint64_t kAbScoutFrames = 60;   // frames to see which pipelines the game binds
ID3D12QueryHeap *g_ab_heap = nullptr;     // the game's device (g_debug_device)
resource g_ab_readback = {};
std::atomic<uint32_t> g_ab_next{0};       // timestamps used
std::atomic<bool> g_ab_scouting{false};
std::atomic<bool> g_ab_on{false};
std::atomic<bool> g_ab_serial{false};  // the test's request: each timed dispatch between UAV barriers
struct AbStamp
{
    uint64_t frame;
    int side;
    uint32_t crc, timer;
    uint32_t x, y, z;
    bool background;  // the sim's window wasn't in front: another window may have had the GPU (left out)
};
std::atomic<bool> g_ab_foreground{true};  // the sim's window in front, as of the last present
std::mutex g_ab_mutex;                    // guards the fields below
std::unordered_set<uint64_t> g_ab_bound;  // scouting: the mod's compute pipelines the game bound
// the test's frame: a new one (and the other side) when a pipeline in the test is bound again, so a frame is
// one of each that the game renders, whatever the presents do (frame generation presents twice)
std::unordered_set<uint64_t> g_ab_in_frame;
uint64_t g_ab_frame = 0;
uint64_t g_ab_seed = 0;  // the sides' order (ab::side_of), new each test
int g_ab_side = 0;       // the frame's
std::vector<AbStamp> g_ab_stamps;
bool g_inject = false;
bool g_inject_graphics = false;
fs::path g_data_dir;
thread_local bool t_creating_replacement = false;

uint32_t crc32(const void *data, size_t size)
{
    static const auto table = [] {
        std::array<uint32_t, 256> t = {};
        for (uint32_t i = 0; i < 256; ++i)
        {
            uint32_t c = i;
            for (int k = 0; k < 8; ++k)
                c = (c & 1) ? 0xEDB88320u ^ (c >> 1) : c >> 1;
            t[i] = c;
        }
        return t;
    }();
    uint32_t c = 0xFFFFFFFFu;
    const auto *p = static_cast<const uint8_t *>(data);
    for (size_t i = 0; i < size; ++i)
        c = table[(c ^ p[i]) & 0xFF] ^ (c >> 8);
    return c ^ 0xFFFFFFFFu;
}

std::string hex32(uint32_t v)
{
    char buf[16];
    snprintf(buf, sizeof(buf), "0x%08x", v);
    return buf;
}

std::string hex64(uint64_t v)
{
    char buf[24];
    snprintf(buf, sizeof(buf), "0x%016" PRIx64, v);
    return buf;
}

const char *stage_name(pipeline_subobject_type type)
{
    switch (type)
    {
    case pipeline_subobject_type::vertex_shader: return "vs";
    case pipeline_subobject_type::hull_shader: return "hs";
    case pipeline_subobject_type::domain_shader: return "ds";
    case pipeline_subobject_type::geometry_shader: return "gs";
    case pipeline_subobject_type::pixel_shader: return "ps";
    case pipeline_subobject_type::compute_shader: return "cs";
    case pipeline_subobject_type::amplification_shader: return "as";
    case pipeline_subobject_type::mesh_shader: return "ms";
    default: return nullptr;
    }
}

char register_letter(descriptor_type type)
{
    switch (type)
    {
    case descriptor_type::sampler: return 's';
    case descriptor_type::constant_buffer:
    case descriptor_type::constant_buffer_with_dynamic_offset: return 'b';
    case descriptor_type::unordered_access_view:
    case descriptor_type::buffer_unordered_access_view:
    case descriptor_type::shader_storage_buffer:
    case descriptor_type::shader_storage_buffer_with_dynamic_offset: return 'u';
    default: return 't';
    }
}

void write_line(std::ofstream &file, const std::string &line)
{
    const std::lock_guard lock(g_log_mutex);
    file << line << '\n';
    file.flush();
}

// events.log lines carry the local time, to match them with screenshots.
void event(reshade::log::level level, const std::string &message)
{
    reshade::log::message(level, ("AtmosphereMod: " + message).c_str());
    SYSTEMTIME t;
    GetLocalTime(&t);
    char stamp[16];
    snprintf(stamp, sizeof(stamp), "%02u:%02u:%02u ", t.wHour, t.wMinute, t.wSecond);
    write_line(g_event_log, stamp + message);
}

fs::path resolve_data_dir(HMODULE module)
{
    char value[1024] = "";
    size_t size = sizeof(value);
    if (reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "DataPath", value, &size) && value[0] != '\0')
        return fs::path(std::u8string(reinterpret_cast<const char8_t *>(value)));

    wchar_t module_path[MAX_PATH] = L"";
    GetModuleFileNameW(module, module_path, MAX_PATH);
    return fs::path(module_path).parent_path() / L"AtmosphereMod";
}

void load_names()
{
    std::ifstream file(g_data_dir / "shader_names.tsv");
    std::string crc, entry;
    while (file >> crc >> entry)
        g_names[static_cast<uint32_t>(std::stoul(crc, nullptr, 16))] = entry;
}

std::string entry_name(uint32_t crc);

std::vector<uint8_t> read_file(const fs::path &path)
{
    std::ifstream file(path, std::ios::binary);
    return std::vector<uint8_t>((std::istreambuf_iterator<char>(file)), std::istreambuf_iterator<char>());
}

// The replacements in <DataPath>/shaders, by crc; the forward pass's go to
// `lazy` (their files only).
std::unordered_map<uint32_t, std::vector<uint8_t>> load_replacements(std::unordered_map<uint32_t, fs::path> &lazy)
{
    std::unordered_map<uint32_t, std::vector<uint8_t>> result;
    lazy.clear();
    std::error_code ec;
    for (const auto &item : fs::directory_iterator(g_data_dir / "shaders", ec))
    {
        if (item.path().extension() != ".cso")
            continue;
        uint32_t crc;
        try
        {
            crc = static_cast<uint32_t>(std::stoul(item.path().stem().string(), nullptr, 16));
        }
        catch (const std::exception &)
        {
            continue;
        }
        if (entry_name(crc) == "ph_base")
        {
            lazy[crc] = item.path();
            continue;
        }
        std::vector<uint8_t> code = read_file(item.path());
        if (!code.empty())
            result[crc] = std::move(code);
    }
    return result;
}

// The cloud renderer's other sets' files, <DataPath>/shaders/<kCloudSetDirs>/<crc>.cso, by crc (read when a pipeline
// needs one).
std::array<std::unordered_map<uint32_t, fs::path>, 4> load_set_files()
{
    std::array<std::unordered_map<uint32_t, fs::path>, 4> result;
    for (unsigned s = 1; s < 4; ++s)
    {
        std::error_code ec;
        for (const auto &item : fs::directory_iterator(g_data_dir / "shaders" / kCloudSetDirs[s], ec))
        {
            if (item.path().extension() != ".cso")
                continue;
            try
            {
                result[s][static_cast<uint32_t>(std::stoul(item.path().stem().string(), nullptr, 16))] = item.path();
            }
            catch (const std::exception &)
            {
            }
        }
    }
    return result;
}

// Bit s for each set with a shader for crc (g_mutex held).
uint8_t set_files_for(uint32_t crc)
{
    uint8_t bits = 0;
    for (unsigned s = 1; s < 4; ++s)
        if (g_set_files[s].contains(crc))
            bits |= uint8_t(1u << s);
    return bits;
}

// [ATMOSPHEREMOD] TunablesPath, else <DataPath>/tunables.ini.
fs::path tunables_path()
{
    char value[1024] = "";
    size_t size = sizeof(value);
    if (reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "TunablesPath", value, &size) && value[0] != '\0')
        return fs::path(std::u8string(reinterpret_cast<const char8_t *>(value)));
    return g_data_dir / "tunables.ini";
}

// The EFB app's presets (settings_bridge.h): <DataPath>/presets, Default.ini from the installer.
fs::path presets_dir()
{
    return g_data_dir / "presets";
}

// The hotkeys (hotkeys.h): <DataPath>/hotkeys.ini, which the installer leaves alone.
fs::path hotkeys_path()
{
    return g_data_dir / "hotkeys.ini";
}

// The tunables presets keep: T0..T16 (T14..T16 the add-on's own), R0..R13, C0..C37 (C36, C37 its own), C45 (soft
// cloud edges), C46 (the clouds' fill-in, the app's switch) and C47 (the clouds' density). Not C39 (Aircraft lights
// in cloud): it needs Raytraced Shadows, so a preset shared or loaded on another PC mustn't switch it.
bool known_tunable(char prefix, unsigned index)
{
    return (prefix == 'T' && index < kTunableCount + 3) || (prefix == 'R' && index < kTunableCount) ||
           (prefix == 'C' && (index < kCloudTunableCount + 2 || index == kSolidEdgeKey || index == kCloudFillKey ||
                              index == kCloudDensityKey));
}

// tunables.ini: lines of "<prefix><index> = <value>", T for the atmosphere,
// R for the weather radar and C for the clouds; anything else is ignored.
template <size_t N = kTunableCount>
std::array<float, N> load_tunables(char prefix = 'T')
{
    std::array<float, N> result = {};
    std::ifstream file(tunables_path());
    std::string line;
    const std::string format = std::string(" ") + prefix + "%u = %f";
    while (std::getline(file, line))
    {
        unsigned index;
        float value;
        if (sscanf_s(line.c_str(), format.c_str(), &index, &value) == 2 && index < N)
            result[index] = value;
    }
    return result;
}

// One tunable that an older tunables.ini may not have yet: `fallback` then.
float load_tunable(char prefix, unsigned want, float fallback)
{
    std::ifstream file(tunables_path());
    std::string line;
    const std::string format = std::string(" ") + prefix + "%u = %f";
    float result = fallback;
    while (std::getline(file, line))
    {
        unsigned index;
        float value;
        if (sscanf_s(line.c_str(), format.c_str(), &index, &value) == 2 && index == want)
            result = value;
    }
    return result;
}

pipeline create_replacement(device *dev, pipeline_layout layout, const std::vector<uint8_t> &code, uint32_t crc)
{
    shader_desc cs = {};
    cs.code = code.data();
    cs.code_size = code.size();
    const pipeline_subobject subobject = { pipeline_subobject_type::compute_shader, 1, &cs };

    pipeline result = {};
    t_creating_replacement = true;
    const bool ok = dev->create_pipeline(layout, 1, &subobject, &result);
    t_creating_replacement = false;
    if (!ok)
    {
        event(reshade::log::level::error, "failed to create replacement pipeline for " + hex32(crc) +
              " (does the shader match the root signature? is InjectRootSignature on?)");
        return {};
    }
    return result;
}

// The game's graphics pipeline description with the pixel shader swapped (none: the game's stays), and with
// vs_code its vertex shader too (developers: the light points' capture; `vertex` says whether it went in: a
// pipeline the device refuses with it is made without it).
// Only valid while the game's subobjects are (inside init_pipeline).
pipeline create_graphics_replacement(device *dev, pipeline_layout layout, uint32_t count,
                                     const pipeline_subobject *subobjects, uint32_t ps_index,
                                     const std::vector<uint8_t> &code, uint32_t crc, uint32_t vs_index = UINT32_MAX,
                                     const std::vector<uint8_t> *vs_code = nullptr, bool *vertex = nullptr)
{
    std::vector<pipeline_subobject> copy(subobjects, subobjects + count);
    shader_desc ps = *static_cast<const shader_desc *>(copy[ps_index].data);
    if (!code.empty())
    {
        ps.code = code.data();
        ps.code_size = code.size();
        copy[ps_index].data = &ps;
    }
    const bool with_vertex = vs_index != UINT32_MAX && vs_code != nullptr && !vs_code->empty();
    shader_desc vs = {};
    if (with_vertex)
    {
        vs = *static_cast<const shader_desc *>(copy[vs_index].data);
        vs.code = vs_code->data();
        vs.code_size = vs_code->size();
        copy[vs_index].data = &vs;
    }
    if (vertex != nullptr)
        *vertex = false;

    pipeline result = {};
    t_creating_replacement = true;
    bool ok = dev->create_pipeline(layout, count, copy.data(), &result);
    t_creating_replacement = false;
    if (ok && with_vertex && vertex != nullptr)
        *vertex = true;
    if (!ok && with_vertex)
    {
        event(reshade::log::level::error, "failed to create a graphics pipeline with the replacement vertex shader "
              "(pixel shader " + hex32(crc) + "): its vertex shader stays the sim's");
        if (code.empty())
            return {};
        copy[vs_index].data = subobjects[vs_index].data;
        result = {};
        t_creating_replacement = true;
        ok = dev->create_pipeline(layout, count, copy.data(), &result);
        t_creating_replacement = false;
    }
    if (!ok)
    {
        event(reshade::log::level::error, "failed to create replacement graphics pipeline for pixel shader " +
              hex32(crc) + " (is InjectGraphicsRootSignature on?)");
        return {};
    }
    return result;
}

// The shadow maps' tracer's file for the mod's register space.
fs::path lamp_shadow_file()
{
    return g_data_dir / "shaders" /
           (g_mod_space == 50 ? std::string("lamp_shadows.cso") : "lamp_shadows_space" + std::to_string(g_mod_space) + ".cso");
}

// The tracer on a ch_deferred_shadows pipeline's root signature (none without its file).
pipeline make_lamp_shadows(device *dev, pipeline_layout layout)
{
    std::vector<uint8_t> code;
    {
        const std::shared_lock lock(g_mutex);
        code = g_lamp_shadow_code;
    }
    return code.empty() ? pipeline{} : create_replacement(dev, layout, code, 0);
}

// The airport glow's lattice's file for the mod's register space.
fs::path glow_lattice_file()
{
    return g_data_dir / "shaders" /
           (g_mod_space == 50 ? std::string("glow_lattice.cso") : "glow_lattice_space" + std::to_string(g_mod_space) + ".cso");
}

// The lattice's shader on a ch_volumetric_clouds_render pipeline's root signature (none without its file).
pipeline make_glow_lattice(device *dev, pipeline_layout layout)
{
    std::vector<uint8_t> code;
    {
        const std::shared_lock lock(g_mutex);
        code = g_glow_lattice_code;
    }
    return code.empty() ? pipeline{} : create_replacement(dev, layout, code, 0);
}

std::string entry_name(uint32_t crc)
{
    const std::shared_lock lock(g_mutex);
    const auto it = g_names.find(crc);
    return it != g_names.end() ? it->second : std::string();
}

void log_shader(uint32_t crc, const char *stage, pipeline_layout layout)
{
    {
        const std::lock_guard lock(g_seen_mutex);
        if (!g_seen_shaders.insert(crc).second)
            return;
    }
    const std::string entry = entry_name(crc);
    write_line(g_pipeline_log, hex32(crc) + '\t' + stage + '\t' + (entry.empty() ? "?" : entry) +
               '\t' + hex64(layout.handle));
}

const char *factor_name(blend_factor f)
{
    static const char *const kNames[] = { "0", "1", "sc", "1-sc", "dc", "1-dc", "sa", "1-sa", "da", "1-da", "k",
                                          "1-k", "ka", "1-ka", "sa_sat", "s1c", "1-s1c", "s1a", "1-s1a" };
    const auto i = static_cast<uint32_t>(f);
    return i < std::size(kNames) ? kNames[i] : "?";
}

const char *op_name(blend_op op)
{
    static const char *const kNames[] = { "+", "-", "rev-", "min", "max" };
    const auto i = static_cast<uint32_t>(op);
    return i < std::size(kNames) ? kNames[i] : "?";
}

// A graphics pipeline's outputs for graphics.tsv: its render targets' formats
// (DXGI), the depth test and write, and RT0's and RT1's blending as
// "x*src op y*dst, a: x op y" ("s1c" and "s1a" are dual-source factors,
// SV_Target1). `summary` gets the blending and depth, for the draw log.
std::string describe_output(uint32_t count, const pipeline_subobject *subobjects, std::string &summary)
{
    std::string rts = "-", depth = "-", rt[2] = { "-", "-" }, coverage;
    for (uint32_t i = 0; i < count; ++i)
    {
        const pipeline_subobject &s = subobjects[i];
        if (s.data == nullptr)
            continue;
        if (s.type == pipeline_subobject_type::render_target_formats)
        {
            rts = std::to_string(s.count) + " RT";
            for (uint32_t r = 0; r < s.count; ++r)
                rts += (r ? "," : " ") + std::to_string(static_cast<uint32_t>(static_cast<const format *>(s.data)[r]));
        }
        else if (s.type == pipeline_subobject_type::depth_stencil_state)
        {
            const auto &d = *static_cast<const depth_stencil_desc *>(s.data);
            depth = std::string(d.depth_enable ? "depth test" : "no depth test") + (d.depth_write_mask ? "+write" : "");
        }
        else if (s.type == pipeline_subobject_type::blend_state)
        {
            const auto &b = *static_cast<const blend_desc *>(s.data);
            for (int r = 0; r < 2; ++r)
            {
                char buf[128];
                if (b.blend_enable[r])
                    snprintf(buf, sizeof(buf), "%s*src %s %s*dst, a: %s %s %s, mask %X",
                             factor_name(b.source_color_blend_factor[r]), op_name(b.color_blend_op[r]),
                             factor_name(b.dest_color_blend_factor[r]), factor_name(b.source_alpha_blend_factor[r]),
                             op_name(b.alpha_blend_op[r]), factor_name(b.dest_alpha_blend_factor[r]),
                             b.render_target_write_mask[r]);
                else
                    snprintf(buf, sizeof(buf), "off, mask %X", b.render_target_write_mask[r]);
                rt[r] = buf;
            }
            if (b.alpha_to_coverage_enable)
                coverage = ", alpha to coverage";
        }
    }
    summary = "RT0 " + rt[0] + " | RT1 " + rt[1] + " | " + depth + coverage;
    return rts + '\t' + depth + '\t' + rt[0] + '\t' + rt[1] + coverage;
}

// The forward pass's blending, for its fog (tools/patch_dxil.py
// patch_forward_fog, FOG_*), by what it draws into. Into the scene colour
// (R11G11B10_FLOAT): 1 dual source (src0 + src1 dst), 2 alpha, 3
// premultiplied alpha, 4 additive. Into the refraction buffer (one
// RGBA16F target, premultiplied: refraction offsets, blur and coverage, not
// colour): 5, the fog fades them. 0 for anything else, which keeps the stock
// shader (opaque: MSFS draws those before its clouds, whose fog covers them;
// other buffers, which aren't colour).
uint32_t forward_fog_mode(uint32_t count, const pipeline_subobject *subobjects)
{
    format rt0 = format::unknown;
    uint32_t targets = 0;
    for (uint32_t i = 0; i < count; ++i)
        if (subobjects[i].type == pipeline_subobject_type::render_target_formats && subobjects[i].data != nullptr &&
            subobjects[i].count > 0)
        {
            rt0 = static_cast<const format *>(subobjects[i].data)[0];
            targets = subobjects[i].count;
        }
    for (uint32_t i = 0; i < count; ++i)
    {
        if (subobjects[i].type != pipeline_subobject_type::blend_state || subobjects[i].data == nullptr)
            continue;
        const auto &b = *static_cast<const blend_desc *>(subobjects[i].data);
        if (!b.blend_enable[0] || b.color_blend_op[0] != blend_op::add)
            return 0;
        const blend_factor src = b.source_color_blend_factor[0], dst = b.dest_color_blend_factor[0];
        if (rt0 == format::r16g16b16a16_float && targets == 1)
            return src == blend_factor::one && dst == blend_factor::one_minus_source_alpha ? 5 : 0;
        if (rt0 != format::r11g11b10_float)
            return 0;
        if (src == blend_factor::one && dst == blend_factor::source1_color)
            return 1;
        if (src == blend_factor::source_alpha && dst == blend_factor::one_minus_source_alpha)
            return 2;
        if (src == blend_factor::one && dst == blend_factor::one_minus_source_alpha)
            return 3;
        if (dst == blend_factor::one && (src == blend_factor::one || src == blend_factor::source_alpha))
            return 4;
        return 0;
    }
    return 0;
}

// Every graphics pipeline with a pixel shader, once: graphics.tsv, and its
// shader for the capture's draw log.
void record_graphics(pipeline pipe, uint32_t crc, uint32_t count, const pipeline_subobject *subobjects)
{
    GraphicsShader ps;
    ps.crc = crc;
    const std::string fields = describe_output(count, subobjects, ps.blend);
    {
        const std::unique_lock lock(g_mutex);
        if (const auto it = g_names.find(crc); it != g_names.end())
            ps.entry = it->second;
        ps.beam = std::any_of(std::begin(kBeamEntries), std::end(kBeamEntries),
                              [&ps](const char *entry) { return ps.entry == entry; });
        if (!g_graphics.try_emplace(pipe.handle, ps).second)
            return;  // (init_pipeline repeats for the same handle)
    }
    write_line(g_graphics_log, hex32(crc) + '\t' + (ps.entry.empty() ? "?" : ps.entry) + '\t' + hex64(pipe.handle) +
               '\t' + fields);
}

// Two frames: MSFS records a frame's command lists across presents (and frame
// generation presents twice per rendered frame), so one often caught a fragment.
constexpr uint64_t kDrawLogFrames = 2;

bool draw_log_on()
{
    const uint64_t first = g_draw_log_frame.load(std::memory_order_relaxed);
    const uint64_t frame = g_frame.load(std::memory_order_relaxed);
    return frame >= first && frame < first + kDrawLogFrames;
}

// A timestamp on the list now, for the draw log's GPU time: "#index", or "-" without one.
std::string gpu_timestamp(command_list *cmd_list, CommandListState &state)
{
    if (g_timer_heap == nullptr || !state.timeable || cmd_list->get_device() != g_debug_device)
        return "-";
    const uint32_t index = g_timer_next.fetch_add(1, std::memory_order_relaxed);
    if (index >= kGpuTimers)
        return "-";
    reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())
        ->EndQuery(g_timer_heap, D3D12_QUERY_TYPE_TIMESTAMP, index);
    state.timers.push_back(index);
    return '#' + std::to_string(index);
}

void log_draw(command_list *cmd_list, const std::string &what)
{
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr)
        return;
    GraphicsShader ps;
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_graphics.find(state->graphics_any.handle); it != g_graphics.end())
            ps = it->second;
    }
    std::string line = "draw\t" + hex64(reinterpret_cast<uintptr_t>(cmd_list)) + '\t' +
                       std::to_string(state->draw_index++) + '\t' + what + '\t' + hex32(ps.crc) + '\t' +
                       (ps.entry.empty() ? "?" : ps.entry) + '\t' + ps.blend + '\t' + gpu_timestamp(cmd_list, *state);
    const std::lock_guard lock(g_draw_log_mutex);
    if (g_draw_log.size() < kDrawLogMax)
        g_draw_log.push_back(std::move(line));
}

void write_draw_log()
{
    std::vector<std::string> lines;
    {
        const std::lock_guard lock(g_draw_log_mutex);
        lines.swap(g_draw_log);
    }
    // Each entry's GPU time: from its timestamp to the next one on its list (the next
    // draw or dispatch, or the list's close), so what the list does in between (copies,
    // clears, barriers) counts to the entry before it.
    const uint32_t timers = std::min(g_timer_next.load(), kGpuTimers);
    const uint64_t frequency = g_timer_frequency.load();
    std::vector<uint64_t> ticks;
    if (timers > 0 && frequency > 0 && g_debug_device != nullptr)
    {
        void *mapped = nullptr;
        if (g_debug_device->map_buffer_region(g_timer_readback, 0, uint64_t(timers) * 8, map_access::read_only,
                                              &mapped) && mapped)
        {
            ticks.assign(static_cast<const uint64_t *>(mapped), static_cast<const uint64_t *>(mapped) + timers);
            g_debug_device->unmap_buffer_region(g_timer_readback);
        }
    }
    std::vector<double> micros(lines.size(), -1.0);
    std::vector<uint64_t> at(lines.size(), 0);  // the timestamps of the entries timed (both ends)
    std::unordered_map<std::string, std::pair<size_t, uint64_t>> open;  // list -> its last timed entry
    double total = 0.0;
    for (size_t i = 0; i < lines.size() && !ticks.empty(); ++i)
    {
        const size_t hash = lines[i].rfind("\t#");
        if (hash == std::string::npos)
            continue;
        const uint32_t index = uint32_t(std::stoul(lines[i].substr(hash + 2)));
        const size_t tab = lines[i].find('\t');
        const std::string list = lines[i].substr(tab + 1, lines[i].find('\t', tab + 1) - tab - 1);
        const uint64_t t = index < ticks.size() ? ticks[index] : 0;
        if (const auto it = open.find(list); it != open.end())
        {
            const auto [before, t0] = it->second;
            if (t0 != 0 && t >= t0 && t - t0 < frequency)  // (under a second: else not run yet)
            {
                total += micros[before] = double(t - t0) * 1e6 / double(frequency);
                at[before] = t0;
                at[i] = t;
            }
        }
        if (lines[i].rfind("close\t", 0) == 0)
            open.erase(list);
        else
            open[list] = {i, t};
    }
    // ... and when, from the first: the GPU's timeline, with its idle gaps between the lists
    uint64_t first = UINT64_MAX, last = 0;
    for (const uint64_t t : at)
        if (t != 0)
            first = std::min(first, t), last = std::max(last, t);
    const fs::path dir = g_data_dir / "logs" / "captures";
    std::error_code ec;
    fs::create_directories(dir, ec);
    std::ofstream file(dir / (std::to_string(g_draw_log_id) + "_draws.tsv"));
    file << "kind\tcommand list\tindex\twhat\tcrc32\tentry\tblending and depth\tgpu us\tgpu at us\n";
    for (size_t i = 0; i < lines.size(); ++i)
    {
        const size_t hash = lines[i].rfind("\t#");
        if (hash == std::string::npos)
        {
            file << lines[i] << '\n';
            continue;
        }
        char us[32] = "-", when[32] = "-";
        if (micros[i] >= 0.0)
            snprintf(us, sizeof(us), "%.1f", micros[i]);
        if (at[i] != 0)
            snprintf(when, sizeof(when), "%.1f", double(at[i] - first) * 1e6 / double(frequency));
        file << lines[i].substr(0, hash) << '\t' << us << '\t' << when << '\n';
    }
    char timing[160] = "no GPU times (no timestamps, or not read back)";
    if (!ticks.empty() && last > first)
        snprintf(timing, sizeof(timing), "%u GPU timestamps, %.2f ms of GPU time between them over %.2f ms", timers,
                 total / 1000.0, double(last - first) * 1e3 / double(frequency));
    else if (!ticks.empty())
        snprintf(timing, sizeof(timing), "%u GPU timestamps, %.2f ms of GPU time between them", timers, total / 1000.0);
    event(reshade::log::level::info, "capture " + std::to_string(g_draw_log_id) + ": " +
          std::to_string(lines.size()) + " draws and command list executions logged; " + timing);
}

std::string describe_param(const LayoutParam &param)
{
    std::string out;
    char buf[96];
    switch (param.type)
    {
    case pipeline_layout_param_type::push_constants:
        snprintf(buf, sizeof(buf), "root constants b%u space%u x%u dwords", param.constants.dx_register_index,
                 param.constants.dx_register_space, param.constants.count);
        return buf;
    case pipeline_layout_param_type::push_descriptors:
        out = "root descriptor";
        break;
    default:
        out = "descriptor table";
        break;
    }
    for (const auto &range : param.ranges)
    {
        snprintf(buf, sizeof(buf), " %c%u space%u x%u", register_letter(range.type), range.dx_register_index,
                 range.dx_register_space, range.count);
        out += buf;
    }
    return out;
}

void log_layout(uint32_t crc, const std::string &entry, pipeline_layout layout)
{
    std::vector<LayoutParam> params;
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_layouts.find(layout.handle); it != g_layouts.end())
            params = it->second;
    }
    std::string text = entry + ' ' + hex32(crc) + " layout " + hex64(layout.handle) +
                       (params.empty() ? " (not seen at creation)" : "") + '\n';
    for (size_t i = 0; i < params.size(); ++i)
        text += "  [" + std::to_string(i) + "] " + describe_param(params[i]) + '\n';
    write_line(g_layout_log, text);
}

void log_dispatch(const TrackedPipeline &info, const std::string &size)
{
    const std::string line = hex32(info.crc) + '\t' + info.entry + '\t' + size;
    {
        const std::lock_guard lock(g_seen_mutex);
        if (!g_seen_dispatches.insert(line).second)
            return;
    }
    write_line(g_dispatch_log, line);
}

void retire(device *dev, pipeline pipe)
{
    if (pipe.handle != 0)
        g_graveyard.push_back({ dev, pipe, g_frame.load(), std::chrono::steady_clock::now() });  // caller holds g_mutex
}

void join_set_thread();

void reload(device *dev)
{
    join_set_thread();  // (its pipelines would come from the old files)
    std::unordered_map<uint32_t, fs::path> lazy;
    auto fresh = load_replacements(lazy);
    auto set_files = load_set_files();
    auto lamp_shadow_code = read_file(lamp_shadow_file());
    auto glow_lattice_code = read_file(glow_lattice_file());
    const auto tunables = load_tunables();
    const auto radar_tunables = load_tunables('R');
    const auto cloud_tunables = load_tunables<kCloudTunableCount>('C');
    const float ozone_setting = load_tunables<kTunableCount + 1>()[kTunableCount];  // T14
    weather::set_haze_field(load_tunable('T', 15, 1.0f) > 0.0f);
    weather::set_haze_strength(load_tunable('T', 16, 1.0f));
    weather::set_ground_clear(load_tunable('C', 48, float(anchor::kGroundClearM)));  // (developers: the density's clearance)
    // (the airport glow and the lights' aureoles: in the release from 18 Dec, at the values the user tested with)
    g_glow_strength.store(std::max(load_tunable('C', 49, 2.5f), 0.0f), std::memory_order_relaxed);
    g_glow_lamps.store(std::max(load_tunable('C', 53, 2.5f), 0.0f), std::memory_order_relaxed);
    g_glow_lattice.store(load_tunable('C', 54, 1.0f) != 0.0f, std::memory_order_relaxed);
    g_fog_resolved.store(load_tunable('C', 56, 1.0f) != 0.0f, std::memory_order_relaxed);
    g_aureole_strength.store(std::max(load_tunable('C', 50, 1.0f), 0.0f), std::memory_order_relaxed);
    g_aureole_width.store(std::clamp(load_tunable('C', 51, 1.0f), 0.1f, 20.0f), std::memory_order_relaxed);
    g_aureole_reach.store(std::clamp(load_tunable('C', 52, 12.0f), 0.0f, 20.0f), std::memory_order_relaxed);
    for (int c = 0; c < glow_map::kClasses; ++c)
        g_light_levels[c].store(std::clamp(load_tunable('C', 57 + c, 1.0f), 0.01f, 100.0f), std::memory_order_relaxed);
    g_light_mode.store(std::clamp(int(std::lround(load_tunable('C', 60, 0.0f))), 0, 6), std::memory_order_relaxed);
    g_light_fog.store(load_tunable('C', kLightFogKey, 1.0f) > 0.0f, std::memory_order_relaxed);
    g_light_step_factor.store(std::clamp(load_tunable('C', 61, 2.236f), 1.0f, 5.0f), std::memory_order_relaxed);
    g_light_day_boost.store(std::clamp(load_tunable('C', 63, 5.0f), 1.0f, 25.0f), std::memory_order_relaxed);
    g_light_step_ref.store(std::clamp(load_tunable('C', 62, 3.0f), 1.0f, 5.0f), std::memory_order_relaxed);
    g_cloud_tilt_view.store(load_tunable('T', 17, 0.0f) > 0.0f, std::memory_order_relaxed);
    g_cloud_plane_light.store(std::clamp(load_tunable('C', 36, 0.0f), 0.0f, 1.0f), std::memory_order_relaxed);
    g_cloud_tops.store(std::clamp(int(load_tunable('C', 37, 2.0f)), 0, 2), std::memory_order_relaxed);
    g_own_lights_setting.store(load_tunable('C', kOwnLightsKey, 1.0f), std::memory_order_relaxed);  // (lights in cloud)
    g_own_lights.store(own_lights_bits(load_tunable('C', kOwnLightsKey, 1.0f), load_tunable('C', 0, 1.0f)),
                       std::memory_order_relaxed);
    g_lamp_beam.store(std::clamp(load_tunable('C', 41, 4.0f), 1.0f, 20.0f), std::memory_order_relaxed);  // (their beams)
    g_lamp_glow.store(std::clamp(load_tunable('C', 42, 1.0f), 0.0f, 100.0f), std::memory_order_relaxed);  // (their glow)
    g_lamp_tex.store(std::clamp(load_tunable('C', 44, 0.7f), 0.0f, 2.0f), std::memory_order_relaxed);  // (the wisps)
    g_cloud_ambient.store(std::clamp(load_tunable('C', 43, 1.0f), 0.0f, 4.0f), std::memory_order_relaxed);  // (sky light)
    g_solid_edge.store(std::clamp(load_tunable('C', 45, 150.0f), 0.0f, 4000.0f), std::memory_order_relaxed);  // (edges)
    g_cloud_fill_setting.store(load_tunable('C', 46, 1.0f), std::memory_order_relaxed);  // (the fill-in)
    g_cloud_density.store(std::clamp(load_tunable('C', kCloudDensityKey, 1.0f), 0.0f, kCloudDensityMax),
                          std::memory_order_relaxed);  // (the clouds' density)
    g_cloud_fill.store(cloud_fill_bits(load_tunable('C', 46, 1.0f), load_tunable('C', 0, 1.0f)),
                       std::memory_order_relaxed);
    g_old_fog.store(load_tunable('C', 40, 0.0f) > 0.0f, std::memory_order_relaxed);     // (the earlier in-cloud fog)
    g_fog_field_off.store(load_tunable('C', 40, 0.0f) < 0.0f, std::memory_order_relaxed);  // (... or without its field)
    struct Job
    {
        uint64_t handle;
        uint32_t crc;
        pipeline_layout layout;
        device *dev;
        bool shadows;  // ch_deferred_shadows with the TLAS's slot: the shadow maps' tracer too
        bool lattice;  // ch_volumetric_clouds_render: the airport glow's lattice too
    };
    std::vector<Job> jobs;
    size_t graphics = 0;
    {
        const std::unique_lock lock(g_mutex);
        g_replacements = fresh;
        g_lazy_replacements = std::move(lazy);
        g_set_files = std::move(set_files);
        g_lamp_shadow_code = std::move(lamp_shadow_code);
        g_glow_lattice_code = std::move(glow_lattice_code);
        for (auto &[handle, info] : g_pipelines)  // (made again from the new files when next needed)
        {
            for (pipeline &p : info.sets)
                retire(info.dev != nullptr ? info.dev : dev, std::exchange(p, pipeline{}));
            info.set_files = info.graphics ? 0 : set_files_for(info.crc);
        }
        g_tunables = tunables;
        g_radar_tunables = radar_tunables;
        g_cloud_tunables = cloud_tunables;
        g_ozone_setting = ozone_setting;
        for (const auto &[handle, info] : g_pipelines)
        {
            if (info.graphics)
                graphics += info.replacement.handle != 0;  // rebuilt only at creation
            else if (info.replacement.handle != 0 || fresh.contains(info.crc))
                jobs.push_back({ handle, info.crc, info.layout, info.dev != nullptr ? info.dev : dev,
                                 info.entry == "ch_deferred_shadows" && info.tlas_param != UINT32_MAX,
                                 info.entry == "ch_volumetric_clouds_render" && info.mod_param != UINT32_MAX });
        }
    }

    size_t replaced = 0, skipped = 0;
    for (const Job &job : jobs)
    {
        pipeline replacement = {};
        if (const auto it = fresh.find(job.crc); it != fresh.end())
        {
            bool layout_alive;
            {
                const std::shared_lock lock(g_mutex);
                layout_alive = g_layouts.contains(job.layout.handle);
            }
            if (layout_alive)
                replacement = create_replacement(job.dev, job.layout, it->second, job.crc);
            else
                ++skipped;
        }
        const pipeline tracer = job.shadows && replacement.handle != 0 ? make_lamp_shadows(job.dev, job.layout) : pipeline{};
        const pipeline lattice = job.lattice && replacement.handle != 0 ? make_glow_lattice(job.dev, job.layout) : pipeline{};

        const std::unique_lock lock(g_mutex);
        const auto info = g_pipelines.find(job.handle);
        if (info == g_pipelines.end())
        {
            retire(job.dev, replacement);
            retire(job.dev, tracer);
            retire(job.dev, lattice);
            continue;
        }
        retire(job.dev, info->second.replacement);
        info->second.replacement = replacement;
        if (replacement.handle != 0)
            info->second.shader_index = shader_index_locked(info->second.crc);
        replaced += replacement.handle != 0;
        if (job.shadows)  // (the shadow maps' tracer, from its file again)
        {
            retire(job.dev, info->second.lamp_shadows);
            info->second.lamp_shadows = tracer;
        }
        else
        {
            retire(job.dev, tracer);
        }
        if (job.lattice)  // (the glow's lattice, from its file again)
        {
            retire(job.dev, info->second.glow_lattice);
            info->second.glow_lattice = lattice;
        }
        else
        {
            retire(job.dev, lattice);
        }
    }
    event(reshade::log::level::info, "reloaded " + std::to_string(fresh.size()) + " shader(s) and tunables; " +
          std::to_string(replaced) + " compute pipeline(s) replaced" +
          (skipped ? ", " + std::to_string(skipped) + " skipped (root signature gone)" : "") +
          (graphics ? "; " + std::to_string(graphics) +
                      " graphics pipeline(s) keep their shader (new tunables apply, a shader change needs a restart)"
                    : ""));
}

// The cloud renderer's other sets' pipelines (g_set_files) for the pipelines bound while their rare features were on
// (g_set_needed), made in a background thread: switching C36, the tilt view or the lights on doesn't stall a frame, it
// shows once they're made (the plain set, or the sides one, runs meanwhile; the lights wait, own_lights_active). The
// present thread starts it (on_present).
void make_set_pipelines()
{
    const std::lock_guard thread_lock(g_set_thread_mutex);
    if (g_set_thread.joinable())
        g_set_thread.join();  // (the last one, done: g_set_busy was false)
    g_set_busy = true;
    std::set<std::pair<uint64_t, unsigned>> needed;
    {
        const std::lock_guard lock(g_set_needed_mutex);
        needed.swap(g_set_needed);
        g_set_stale = false;
    }
    g_set_thread = std::thread([needed = std::move(needed)] {
        struct Job
        {
            uint64_t handle;
            unsigned set;
            uint32_t crc;
            pipeline_layout layout;
            device *dev;
            fs::path file;
        };
        std::vector<Job> jobs;
        {
            const std::shared_lock lock(g_mutex);
            for (const auto &[handle, set] : needed)
                if (const auto it = g_pipelines.find(handle); it != g_pipelines.end() && set > 0 && set < 4)
                {
                    const TrackedPipeline &info = it->second;
                    if (const auto file = g_set_files[set].find(info.crc);
                        !info.graphics && info.replacement.handle != 0 && info.sets[set].handle == 0 &&
                        info.dev != nullptr && file != g_set_files[set].end() && g_layouts.contains(info.layout.handle))
                        jobs.push_back({handle, set, info.crc, info.layout, info.dev, file->second});
                }
        }
        std::array<size_t, 4> made = {}, tried = {};
        for (const Job &job : jobs)
        {
            ++tried[job.set];
            const std::vector<uint8_t> code = read_file(job.file);
            const pipeline made_pipe = code.empty() ? pipeline{} : create_replacement(job.dev, job.layout, code, job.crc);
            const std::unique_lock lock(g_mutex);
            const auto it = g_pipelines.find(job.handle);
            if (it == g_pipelines.end() || made_pipe.handle == 0 || it->second.sets[job.set].handle != 0)
            {
                retire(job.dev, made_pipe);
                continue;
            }
            it->second.sets[job.set] = made_pipe;
            ++made[job.set];
        }
        static constexpr const char *kWhy[4] = {"", "Sun-facing cloud sides or the tilt view on",
                                                "the aircraft lights in cloud running", "both"};
        for (unsigned s = 1; s < 4; ++s)
            if (tried[s] != 0)
                event(made[s] == tried[s] ? reshade::log::level::info : reshade::log::level::warning,
                      std::string("the cloud shaders' ") + kCloudSetDirs[s] + " set (" + kWhy[s] + "): " +
                          std::to_string(made[s]) + " of " + std::to_string(tried[s]) + " pipeline(s) made");
        g_set_busy = false;
    });
}

void join_set_thread()
{
    const std::lock_guard thread_lock(g_set_thread_mutex);
    if (g_set_thread.joinable())
        g_set_thread.join();
}

void collect_garbage(uint64_t frame)
{
    std::vector<Retired> dead;
    {
        const std::unique_lock lock(g_mutex);
        const auto now = std::chrono::steady_clock::now();
        const auto split = std::partition(g_graveyard.begin(), g_graveyard.end(), [&](const Retired &r) {
            return frame - r.frame < kGraveyardFrames || now - r.time < kGraveyardTime;
        });
        dead.assign(split, g_graveyard.end());
        g_graveyard.erase(split, g_graveyard.end());
    }
    for (const Retired &r : dead)
        r.dev->destroy_pipeline(r.pipe);
}

// ---------------------------------------------------------------- root signature injection

const descriptor_range *first_range(const pipeline_layout_param &param)
{
    switch (param.type)
    {
    case pipeline_layout_param_type::descriptor_table:
        return param.descriptor_table.count ? param.descriptor_table.ranges : nullptr;
    case pipeline_layout_param_type::descriptor_table_with_flags:
        return param.descriptor_table_with_flags.count ? param.descriptor_table_with_flags.ranges : nullptr;
    default:
        return nullptr;
    }
}

bool is_table(const pipeline_layout_param &param, char letter, uint32_t count)
{
    const descriptor_range *range = first_range(param);
    return range != nullptr && register_letter(range->type) == letter && range->dx_register_index == 0 &&
           range->dx_register_space == 0 && range->count == count;
}

// The game's global compute root signature (see rootsigs.log).
bool is_global_compute_layout(uint32_t count, const pipeline_layout_param *params)
{
    return count == 5 &&
           params[0].type == pipeline_layout_param_type::push_constants &&
           params[0].push_constants.dx_register_space == 222 && params[0].push_constants.count == 2 &&
           is_table(params[1], 't', 80) && is_table(params[2], 'b', 16) &&
           is_table(params[3], 's', 16) && is_table(params[4], 'u', 8);
}

// The global graphics root signature (rootsigs.log): the same root constants,
// then a t/b/s table triple per shader stage, then the UAV table.
bool is_global_graphics_layout(uint32_t count, const pipeline_layout_param *params)
{
    if (count != 23 || params[0].type != pipeline_layout_param_type::push_constants ||
        params[0].push_constants.dx_register_space != 222 || params[0].push_constants.count != 2 ||
        !is_table(params[22], 'u', 8))
        return false;
    for (uint32_t i = 1; i < 22; i += 3)
        if (!is_table(params[i], 't', 80) || !is_table(params[i + 1], 'b', 16) || !is_table(params[i + 2], 's', 16))
            return false;
    return true;
}

std::vector<LayoutParam> to_layout_params(uint32_t count, const pipeline_layout_param *params)
{
    std::vector<LayoutParam> copy(count);
    for (uint32_t i = 0; i < count; ++i)
    {
        const pipeline_layout_param &p = params[i];
        LayoutParam &c = copy[i];
        c.type = p.type;
        switch (p.type)
        {
        case pipeline_layout_param_type::push_constants:
            c.constants = p.push_constants;
            break;
        case pipeline_layout_param_type::push_descriptors:
            c.ranges = { p.push_descriptors };
            break;
        case pipeline_layout_param_type::descriptor_table:
        case pipeline_layout_param_type::push_descriptors_with_ranges:
            c.ranges.assign(p.descriptor_table.ranges, p.descriptor_table.ranges + p.descriptor_table.count);
            break;
        case pipeline_layout_param_type::descriptor_table_with_flags:
        case pipeline_layout_param_type::push_descriptors_with_ranges_and_flags:
            for (uint32_t r = 0; r < p.descriptor_table_with_flags.count; ++r)
                c.ranges.push_back(p.descriptor_table_with_flags.ranges[r]);
            break;
        }
    }
    return copy;
}

// (from the first'th on)
std::string describe_params(const std::vector<LayoutParam> &params, size_t first = 0)
{
    std::string out;
    for (size_t i = first; i < params.size(); ++i)
        out += " [" + std::to_string(i) + "] " + describe_param(params[i]) + ';';
    return out;
}

// Logs if the device has been removed; a removed device is what makes the
// game's next D3D12 call fail.
void check_device(device *dev, const char *where)
{
    if (dev->get_api() != device_api::d3d12)
        return;
    const HRESULT reason = reinterpret_cast<ID3D12Device *>(dev->get_native())->GetDeviceRemovedReason();
    if (FAILED(reason))
    {
        char buf[64];
        snprintf(buf, sizeof(buf), "0x%08lx", static_cast<unsigned long>(reason));
        event(reshade::log::level::error, std::string("device removed (") + buf + ") after " + where);
    }
}

bool on_create_pipeline_layout(device *, uint32_t &param_count, pipeline_layout_param *&params)
{
    const bool compute = is_global_compute_layout(param_count, params);
    const bool graphics = is_global_graphics_layout(param_count, params);
    const bool inject = (compute && g_inject) || (graphics && g_inject_graphics);
    write_line(g_rootsig_log, std::string("create") + (compute ? " [global compute]" : "") +
               (graphics ? " [global graphics]" : "") + (inject ? " [injecting]" : "") +
               describe_params(to_layout_params(param_count, params)));
    if (!inject)
        return false;

    // ReShade re-creates the root signature from this array before the event
    // returns, keeping the original root-signature and range flags.
    thread_local std::vector<pipeline_layout_param> extended;
    extended.assign(params, params + param_count);

    constant_range constants = {};
    constants.dx_register_space = g_mod_space;
    constants.count = sizeof(ModParams) / 4;
    constants.visibility = shader_stage::all;
    extended.emplace_back(constants);

    // Both signatures also get the debug buffer as a root UAV. Graphics:
    // 23 + 16 + 2 = 41 of the 64 root-signature dwords.
    descriptor_range debug = {};  // single buffer UAV becomes a root UAV
    debug.dx_register_space = g_mod_space;
    debug.count = 1;
    debug.visibility = shader_stage::all;
    debug.type = descriptor_type::buffer_unordered_access_view;
    extended.emplace_back(debug);

    // Compute also gets the cloud tunables as a root CBV, b1 space50 (one
    // buffer: like the debug UAV, a root descriptor): 6 + 16 + 2 + 2 = 26 dwords.
    if (compute)
    {
        descriptor_range cloud = {};
        cloud.dx_register_index = 1;
        cloud.dx_register_space = g_mod_space;
        cloud.count = 1;
        cloud.visibility = shader_stage::all;
        cloud.type = descriptor_type::constant_buffer;
        extended.emplace_back(cloud);

        // ... and MSFS's ray-tracing scene (its TLAS) as a root SRV, t0 space50,
        // for the aircraft's shadow with Raytraced Shadows: 28 of the 64 dwords
        descriptor_range tlas = {};
        tlas.dx_register_space = g_mod_space;
        tlas.count = 1;
        tlas.visibility = shader_stage::all;
        tlas.type = descriptor_type::acceleration_structure;
        extended.emplace_back(tlas);
    }

    params = extended.data();
    param_count = static_cast<uint32_t>(extended.size());
    return true;
}

// Our root constants: ModParams at b0 space50.
bool is_mod_param(const pipeline_layout_param &param)
{
    return param.type == pipeline_layout_param_type::push_constants &&
           param.push_constants.dx_register_space == g_mod_space && param.push_constants.dx_register_index == 0;
}

// The cloud tunables' root CBV, b1 space50. (Only as a root descriptor: a table there would take a descriptor
// heap's slot, not the buffer's address.)
bool is_cloud_param(const pipeline_layout_param &param)
{
    return param.type == pipeline_layout_param_type::push_descriptors &&
           param.push_descriptors.type == descriptor_type::constant_buffer && param.push_descriptors.count == 1 &&
           param.push_descriptors.dx_register_space == g_mod_space && param.push_descriptors.dx_register_index == 1;
}

// ---------------------------------------------------------------- capture

void push_mod_args(command_list *cmd_list, const TrackedPipeline &info, const std::array<float, kTunableCount> &tunables)
{
    ModParams p;
    std::copy(tunables.begin(), tunables.begin() + 12, p.tunables);
    std::copy(tunables.begin() + 12, tunables.end(), p.extra);
    if (!info.radar)
        p.extra[1] = g_ozone_scale.load(std::memory_order_relaxed);  // (T13 is the add-on's own)
    if (info.graphics)
    {
        // The constants go through ReShade, which makes info.layout the bound
        // graphics signature. The debug buffer is bound on the native command
        // list: ReShade 6.8.0's push_descriptors binds a graphics root UAV with
        // SetGraphicsRootShaderResourceView, the wrong parameter type. A shader
        // only writes to it while DebugCapture is set, i.e. only after this bind.
        const bool can_capture = g_debug_buffer.handle != 0 && cmd_list->get_device()->get_api() == device_api::d3d12;
        p.debug_capture = can_capture && g_capture.load(std::memory_order_acquire) == Capture::armed;
        if (info.radar)
            p.debug_capture |= 2;  // R0..R13 in the tunables (the replica runs its model only then)
        // bit 6: the debug buffer (20 MB) is bound; bit 9: its station table has
        // the haze rows (the patched ps_deferredRendering reads them then);
        // bits 10-12: the forward pass's blending, for its fog (forward_fog_mode);
        // bit 13: tint what it fogs (C35 > 0, developers; C35 < 0: the mode left
        // 0, no fog); bit 14: the aircraft lights in cloud (the merge's light);
        // bit 7: the 32 MB buffer, for the light points' capture (developers' vertex shaders);
        // bits 3, 4: the airport glow map (developers: read the airport lights now; a map is uploaded);
        // bits 8, 15: the clouds' fill-in (C46: far clouds clamped; developers: the view of its ways);
        // bits 16-31: the frame, as for compute (the fog record's age)
        if (can_capture && !info.radar)
        {
            if (g_rendered_frames.load(std::memory_order_relaxed) == g_glow_read_frame.load(std::memory_order_relaxed))
                p.debug_capture |= kLightReadBit;
            if (g_glow_on.load(std::memory_order_relaxed))
                p.debug_capture |= kGroundGlowBit;
        }
        if (can_capture)
            p.debug_capture |= 64 | kLightPointsBit | (g_haze_rows.load(std::memory_order_relaxed) ? kHazeFieldBit : 0) |
                               (own_lights_active() ? kOwnLightsBit : 0) |
                               (g_fog_resolved.load(std::memory_order_relaxed) ? kFogResolvedBit : 0) |
                               g_cloud_fill.load(std::memory_order_relaxed) |
                               ((g_forward_fog_off.load(std::memory_order_relaxed) ? 0 : info.fog_mode) << 10) |
                               (g_fog_tint.load(std::memory_order_relaxed) ? 1u << 13 : 0) |
                               ((uint32_t(g_frame.load(std::memory_order_relaxed)) & 0xFFFF) << 16);
        p.frame = g_capture_stamp.load(std::memory_order_relaxed);
        cmd_list->push_constants(shader_stage::all_graphics, info.layout, info.mod_param, 0, sizeof(p) / 4, &p);
        if (can_capture)
            reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())->SetGraphicsRootUnorderedAccessView(
                info.mod_param + 1, reinterpret_cast<ID3D12Resource *>(g_debug_buffer.handle)->GetGPUVirtualAddress());
        if ((p.debug_capture & 1) && info.radar)
            ++g_capture_radar_draws;
        return;
    }
    p.debug_capture = g_capture.load(std::memory_order_acquire) == Capture::armed;
    p.frame = g_capture_stamp.load(std::memory_order_relaxed);
    if (p.debug_capture)
        ++g_capture_dispatches;
    // bit 2: the debug buffer is at least 16 KB; bit 3: at least 2 MB. The
    // patched ch_deferred_shadows writes beyond 4 KB (16 KB) only when it sees
    // these, so with an older add-on's smaller buffer it can't write past its end.
    static_assert(kDebugBufferSize >= kDebugRegionShadowGrid + 16 + 4 * 4 * kShadowGrid * kShadowGrid);
    static_assert(kDebugRegionShadowImage + 16 + 4 * kShadowImage * kShadowImage * 8 <= kDebugRegionShadowMask);
    static_assert(kDebugBufferSize >= kDebugRegionShadowMask + 16 + 4 * kShadowMaskStride * kShadowMaskRows);
    // bit 4: at least 4 MB, for patch_output_capture's regions and the
    // aircraft's live shadow window (ch_deferred_shadows writes it every frame
    // and ch_volumetric_clouds_render reads it)
    static_assert([] {
        for (const OutputCapture &o : kOutputCaptures)
            if (o.region + kOutputMaskOffset + 4 * kShadowMaskStride * kShadowMaskRows > kDebugBufferSize)
                return false;
        return true;
    }());
    static_assert(kShadowWindowRegion + kShadowWindowBytes <= kDebugBufferSize);
    // Only with the buffer bound below: bit 4 makes ch_deferred_shadows write
    // every frame, not just while a capture is armed.
    // Bit 6: at least 16 MB, for the weather volume capture (patch_cloud_gen_capture).
    // Bit 7: at least 20 MB, for the cloud types (written by the generator each
    // time it runs, read by the cloud renderer).
    static_assert(kCloudGenRegion + kCloudGenBytes <= kDebugBufferSize);
    static_assert(kCloudTypesRegion + kCloudTypesBytes <= kDebugBufferSize);
    // Bit 12: at least 21 MB, for the in-cloud fog's field (the cloud renderer fills and reads it every frame).
    if (g_debug_view.handle != 0)
        p.debug_capture |= 4 | 8 | 16 | 64 | 128 | (g_fog_field_off.load(std::memory_order_relaxed) ? 0 : kFogFieldBit) |
                           ((uint32_t(g_frame.load(std::memory_order_relaxed)) & 0xFFFF) << 16);
    // bit 9: the station table has the haze rows (the haze field: patch_dxil.py HAZE_ROWS)
    if (g_debug_view.handle != 0 && g_haze_rows.load(std::memory_order_relaxed))
        p.debug_capture |= kHazeFieldBit;
    // bit 8: no thunderstorm cells (C32 <= 0); the cloud generator's stay off.
    // Inverted so that shaders under an add-on without C32 keep them.
    if (g_storms_off.load(std::memory_order_relaxed))
        p.debug_capture |= 256;
    if (g_cloud_tilt_view.load(std::memory_order_relaxed))
        p.debug_capture |= 1u << 14;
    // bit 10: the aircraft lights in cloud (cs_ApplyLights copies the lamps, the cloud renderer its fog profile, the
    // shadow maps' tracer runs)
    if (own_lights_active())
        p.debug_capture |= kLampsOnBit;
    if (g_cloud_tops.load(std::memory_order_relaxed) > 0)
        p.debug_capture |= 1u << 15;  // gentle tops
    // bit 11: C40 > 0 (developers; no shader reads it since 14 Dec)
    if (g_old_fog.load(std::memory_order_relaxed))
        p.debug_capture |= kNearFogOldBit;
    // bit 5: MSFS's TLAS is bound (t0 space50): ch_deferred_shadows traces the
    // aircraft into the shadow window, for Raytraced Shadows
    const uint64_t tlas = g_tlas_va.load(std::memory_order_relaxed);
    const bool bind_tlas = g_debug_view.handle != 0 && tlas != 0 && info.tlas_param != UINT32_MAX &&
                           info.entry == "ch_deferred_shadows" &&
                           g_frame.load(std::memory_order_relaxed) - g_tlas_frame.load(std::memory_order_relaxed) <=
                               kTlasFreshFrames;
    if (auto *state = cmd_list->get_private_data<CommandListState>(); state != nullptr)
        state->tlas_bound = bind_tlas;
    if (bind_tlas)
    {
        p.debug_capture |= 32;
        const resource_view view = { tlas };
        descriptor_table_update update = {};
        update.count = 1;
        update.type = descriptor_type::acceleration_structure;
        update.descriptors = &view;
        cmd_list->push_descriptors(shader_stage::all_compute, info.layout, info.tlas_param, update);
    }
    cmd_list->push_constants(shader_stage::all_compute, info.layout, info.mod_param, 0, sizeof(p) / 4, &p);

    if (g_debug_view.handle != 0)
    {
        descriptor_table_update update = {};
        update.count = 1;
        update.type = descriptor_type::buffer_unordered_access_view;
        update.descriptors = &g_debug_view;
        cmd_list->push_descriptors(shader_stage::all_compute, info.layout, info.mod_param + 1, update);
    }
}

bool region_present(const uint8_t *data, uint32_t offset)
{
    return reinterpret_cast<const uint32_t *>(data + offset)[0] == g_capture_stamp.load();
}

// The sun's shadow maps as ch_deferred_shadows sees them, for the aircraft
// shadow on clouds: per cascade the view -> shadow-map matrix (rows 5k..5k+3,
// normal offset 5k+4), its scale, where the camera falls, and a depth grid
// around it; then the watched passes in the order they ran while armed.
uint64_t dispatch_groups(const std::string &entry)
{
    const std::lock_guard lock(g_seen_mutex);
    const auto it = g_dispatch_groups.find(entry);
    return it == g_dispatch_groups.end() ? 0 : it->second;
}

// Passes patched with patch_output_capture: their output at every 8th pixel
// as <id>_<entry>.f32 beside the capture, and their pass cbuffer.
// The whole Global cbuffer (from ch_deferred_shadows) as <id>_global.txt, one
// register per line: to diff captures (tools/global_diff.py).
void write_global_dump(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    if (!region_present(data, kDebugRegionGlobal))
    {
        file << "\nGlobal cbuffer dump: not captured\n";
        return;
    }
    const fs::path path = dir / (std::to_string(g_capture_id) + "_global.txt");
    std::ofstream out(path);
    const auto *g = reinterpret_cast<const float *>(data + kDebugRegionGlobal + 16);
    const auto *gi = reinterpret_cast<const uint32_t *>(data + kDebugRegionGlobal + 16);
    char line[256];
    for (uint32_t r = 0; r < kGlobalRegisters; ++r)
    {
        snprintf(line, sizeof(line), "Global[%3u] %15.7g %15.7g %15.7g %15.7g   (bits %08x %08x %08x %08x)\n", r,
                 g[r * 4], g[r * 4 + 1], g[r * 4 + 2], g[r * 4 + 3], gi[r * 4], gi[r * 4 + 1], gi[r * 4 + 2],
                 gi[r * 4 + 3]);
        out << line;
    }
    file << "\nGlobal cbuffer dump: " << path.filename().string() << "\n";
}

// The aircraft's live shadow window as the clouds see it: its header and
// level 0 (256 x 256 coverage) as <id>_shadow_window.f32.
void write_shadow_window(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    char line[320];
    const uint8_t *w = data + kShadowWindowRegion;
    const auto *f = reinterpret_cast<const float *>(w);
    const auto *u = reinterpret_cast<const uint32_t *>(w);
    {
        const uint64_t tlas = g_tlas_va.load(), built = g_tlas_frame.load(), now = g_frame.load();
        snprintf(line, sizeof(line), "\nMSFS ray-tracing TLAS: %s0x%" PRIx64 ", built %" PRIu64 " frames ago (traced "
                 "into the window when <= %" PRIu64 ")\n", tlas ? "" : "none ", tlas, now - built, kTlasFreshFrames);
        file << line;
    }
    file << "\nAircraft shadow window (ch_deferred_shadows -> clouds, every frame)";
    if ((u[0] & 0x10000) == 0)
    {
        file << ": empty (no caster near the camera in the sun's shadow map: Raytraced Shadows on, or not written)\n";
        return;
    }
    snprintf(line, sizeof(line),
             ": last written in frame %u (& 0xFFFF; now %u)\n  cascade %u, window %.1f m, A %.1f m, cell %.3f m, "
             "depth per m %.6g, camera depth %.6f\n  U %.6g %.6g %.6g %.1f\n  V %.6g %.6g %.6g %.1f\n"
             "  D %.6g %.6g %.6g %.6f\n",
             u[0] & 0xFFFF, uint32_t(g_frame.load()) & 0xFFFF, u[16], f[17], f[18], f[1], f[2], f[3], f[4], f[5],
             f[6], f[7], f[8], f[9], f[10], f[11], f[12], f[13], f[14], f[15]);
    file << line;
    const fs::path path = dir / (std::to_string(g_capture_id) + "_shadow_window.f32");
    std::ofstream bin(path, std::ios::binary);
    bin.write(reinterpret_cast<const char *>(w + kShadowWindowHeader), 4 * kShadowWindowN0 * kShadowWindowN0);
    snprintf(line, sizeof(line), "  sunlight at the camera through clouds (MSFS's cloud-layer shadow): %.3f, "
             "header frame %u\n", f[20], u[21] & 0xFFFF);
    file << line;
    snprintf(line, sizeof(line), "  level 0: %s (%u x %u float32 coverage)\n", path.filename().string().c_str(),
             kShadowWindowN0, kShadowWindowN0);
    file << line;
}

void write_output_captures(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    char line[256];
    for (const OutputCapture &o : kOutputCaptures)
    {
        const uint64_t groups = dispatch_groups(o.entry);
        const uint32_t width = std::min(uint32_t(groups) * 8 / kShadowMaskStep, kShadowMaskStride);
        const uint32_t height = std::min(uint32_t(groups >> 32) * 8 / kShadowMaskStep, kShadowMaskRows);
        snprintf(line, sizeof(line), "\n%s output", o.entry);
        file << line;
        if (!region_present(data, o.region) || width == 0 || height == 0)
        {
            file << (groups == 0 ? ": not captured (didn't run while armed)\n" : ": not captured\n");
            continue;
        }
        const fs::path path = dir / (std::to_string(g_capture_id) + "_" + o.entry + ".f32");
        std::ofstream bin(path, std::ios::binary);
        for (uint32_t j = 0; j < height; ++j)
            bin.write(reinterpret_cast<const char *>(data + o.region + kOutputMaskOffset + 4 * j * kShadowMaskStride),
                      4 * width);
        snprintf(line, sizeof(line), ": %s (%u x %u float32, every %uth pixel of %u x %u threads)\n",
                 path.filename().string().c_str(), width, height, kShadowMaskStep, uint32_t(groups) * 8,
                 uint32_t(groups >> 32) * 8);
        file << line;
        const uint32_t cb_bytes = reinterpret_cast<const uint32_t *>(data + o.region)[3];
        const auto *c = reinterpret_cast<const float *>(data + o.region + 16);
        for (uint32_t r = 0; r < std::min(cb_bytes / 16, kOutputRegisters); ++r)
        {
            snprintf(line, sizeof(line), "  cb c%-2u %15.7g %15.7g %15.7g %15.7g\n", r, c[r * 4], c[r * 4 + 1],
                     c[r * 4 + 2], c[r * 4 + 3]);
            file << line;
        }
    }
}

// The weather volume generator's dump as <id>_clouds.bin (raw, for
// tools/cloud_capture_view.py), with its texture sizes and first constants in
// the capture text; then the cloud renderer's User cbuffer.
void write_cloud_capture(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    char line[256];
    file << "\nWeather volume generator (ch_cloudDensity)";
    if (!region_present(data, kCloudGenRegion))
    {
        file << ": not captured\n";
    }
    else
    {
        const auto *h = reinterpret_cast<const uint32_t *>(data + kCloudGenRegion);
        const fs::path path = dir / (std::to_string(g_capture_id) + "_clouds.bin");
        std::ofstream bin(path, std::ios::binary);
        bin.write(reinterpret_cast<const char *>(data + kCloudGenRegion), kCloudGenBytes);
        // flags: 1 the live-weather family (weather map), 2 the layer family (presets,
        // injected weather such as Active Sky), 4 its 2D map t4
        const bool map_family = (h[2] & 1) != 0, layer_family = (h[2] & 2) != 0;
        snprintf(line, sizeof(line), ": %s (layout %u, %u x %u threads, %s; view with tools/cloud_capture_view.py)\n",
                 path.filename().string().c_str(), h[1], h[3], h[3],
                 map_family     ? "live weather: the weather-map generator"
                 : layer_family ? "presets or injected weather: the layer generator"
                                : "unknown generator, no textures");
        file << line;
        static const char *const kMapNames[] = { "t4 shape noise", "t5 weather map, keyframe 0",
                                                 "t6 weather map, keyframe 1", "t7 coverage curve",
                                                 "t2 precipitation, keyframe 0", "t3 precipitation, keyframe 1" };
        static const char *const kLayerNames[] = { "t2 shape noise", nullptr, nullptr, "t3 coverage curve",
                                                   "t4 2D map", nullptr };
        if (map_family || layer_family)
            for (uint32_t j = 0; j < 6; ++j)
            {
                const uint32_t *d = h + kCloudGenDims / 4 + 4 * j;
                const char *name = map_family ? kMapNames[j] : kLayerNames[j];
                if (name == nullptr || (d[0] | d[1] | d[2] | d[3]) == 0)
                    continue;
                snprintf(line, sizeof(line), "  %-30s %u x %u x %u, %u mip levels\n", name, d[0], d[1], d[2], d[3]);
                file << line;
            }
        const auto *u = reinterpret_cast<const float *>(data + kCloudGenRegion + kCloudGenUser);
        if (layer_family)
            for (uint32_t j = 0; j < 3; ++j)
            {
                snprintf(line, sizeof(line),
                         "  layer %u: %7.0f - %7.0f m, coverage %.3f, density %.3f, noise mix %.2f %.2f %.2f %.2f\n", j,
                         u[6 * 4 + j], u[7 * 4 + j], u[8 * 4 + j], u[9 * 4 + j], u[(3 + j) * 4], u[(3 + j) * 4 + 1],
                         u[(3 + j) * 4 + 2], u[(3 + j) * 4 + 3]);
                file << line;
            }
        for (uint32_t r = 0; r < 12; ++r)
        {
            snprintf(line, sizeof(line), "  User[%2u]        %15.7g %15.7g %15.7g %15.7g\n", r, u[r * 4], u[r * 4 + 1],
                     u[r * 4 + 2], u[r * 4 + 3]);
            file << line;
        }
        // the METAR anchoring as the generator received it: C20, C21 and the station table
        const auto *cc = reinterpret_cast<const float *>(data + kCloudGenRegion + kCloudGenCloud);
        const uint8_t *table = data + kCloudGenRegion + kCloudGenAnchor;
        const auto *th = reinterpret_cast<const uint32_t *>(table);
        snprintf(line, sizeof(line), "  METAR anchoring as received: strength %.2f, radius %.0f km, %s\n", cc[20],
                 cc[21], th[0] == anchor::kTableMagic ? (std::to_string(th[1]) + " stations").c_str()
                                                      : "no station table");
        file << line;
        for (uint32_t i = 0; th[0] == anchor::kTableMagic && i < anchor::kStations; ++i)
        {
            const auto *st = reinterpret_cast<const float *>(table + 16 + 16 * i);
            if (st[0] == 0.0f && st[1] == 0.0f && st[2] == 0.0f)
                continue;
            snprintf(line, sizeof(line), "    station %u: %.3f %.3f, weight %.2f; slices (C a deck smooth):", i,
                     std::asin(std::clamp(st[2], -1.0f, 1.0f)) * 57.29578f, std::atan2(st[1], st[0]) * 57.29578f,
                     st[3]);
            file << line;
            const auto *rows = reinterpret_cast<const float *>(table + 16 + 16 * anchor::kStations +
                                                               16 * anchor::kSlices * i);
            for (int k = 0; k < anchor::kWeatherSlices; ++k)
            {
                const float *r = rows + 4 * k;
                if (r[1] <= 0.0f)
                    continue;
                snprintf(line, sizeof(line), " %d:%.2f/%.2f/%.1f/%.1f", k, r[0], r[1], r[2], r[3]);
                file << line;
            }
            file << "\n";
        }
        const auto *pp = reinterpret_cast<const float *>(data + kCloudGenRegion + kCloudGenPost);
        for (uint32_t r = 0; r < 8; ++r)
        {
            snprintf(line, sizeof(line), "  PostProcess[%u]  %15.7g %15.7g %15.7g %15.7g\n", r, pp[r * 4],
                     pp[r * 4 + 1], pp[r * 4 + 2], pp[r * 4 + 3]);
            file << line;
        }
    }
    // the cloud types grid as the renderer reads it
    const auto *types = reinterpret_cast<const uint32_t *>(data + kCloudTypesRegion);
    if (types[0] == kCloudTypesMagic)
    {
        const fs::path path = dir / (std::to_string(g_capture_id) + "_types.bin");
        std::ofstream bin(path, std::ios::binary);
        bin.write(reinterpret_cast<const char *>(data + kCloudTypesRegion), kCloudTypesBytes + kCloudAnvilBytes);
        snprintf(line, sizeof(line), "\nCloud types: %s (%u x %u threads, frame %u)\n",
                 path.filename().string().c_str(), types[2], types[2], types[1]);
    }
    else
    {
        snprintf(line, sizeof(line), "\nCloud types: none (%s)\n",
                 types[0] == 0 ? "the layer generator, or not written yet" : "no grid");
    }
    file << line;
    file << "\nCloud renderer User cbuffer (ch_volumetric_clouds_render)";
    if (!region_present(data, kCloudUserRegion))
    {
        file << ": not captured\n";
        return;
    }
    file << "\n";
    const auto *c = reinterpret_cast<const float *>(data + kCloudUserRegion + 16);
    for (uint32_t r = 0; r < 16; ++r)
    {
        snprintf(line, sizeof(line), "  User[%2u] %15.7g %15.7g %15.7g %15.7g\n", r, c[r * 4], c[r * 4 + 1],
                 c[r * 4 + 2], c[r * 4 + 3]);
        file << line;
    }
    // the sky light (SH), raw: per element and channel its 9 coefficients
    file << "Cloud renderer sky light (SH3VecRGBA_Z elements 0 and 1; element 1 lights the clouds)\n";
    for (uint32_t e = 0; e < 2; ++e)
        for (uint32_t ch = 0; ch < 4; ++ch)
        {
            const auto *s = reinterpret_cast<const float *>(data + kCloudShRegion + kCloudShStride * e) + 9 * ch;
            snprintf(line, sizeof(line), "  SH[%u].%c %12.5g %12.5g %12.5g %12.5g %12.5g %12.5g %12.5g %12.5g %12.5g\n",
                     e, "RGBA"[ch], s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7], s[8]);
            file << line;
        }
}

void write_shadow_capture(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    char line[256];
    file << "\nSun shadow maps as seen by ch_deferred_shadows (StructShadowReceiveConstant_Z)";
    if (!region_present(data, kDebugRegionShadow))
    {
        file << ": not captured (pass not patched, or didn't run while armed)\n";
    }
    else
    {
        file << "\n\n";
        const auto *c = reinterpret_cast<const float *>(data + kDebugRegionShadow + 16);
        const auto *ci = reinterpret_cast<const int32_t *>(data + kDebugRegionShadow + 16);
        for (int r = 0; r < 43; ++r)
        {
            const char *what = r < 40 ? (r % 5 == 4 ? "   normal offset" : "")
                             : r == 40 ? "   map size, 1/size"
                             : r == 41 ? "   filter"
                                       : "   .x = cascade count (int)";
            snprintf(line, sizeof(line), "c%-2d %15.7g %15.7g %15.7g %15.7g%s\n", r, c[r * 4], c[r * 4 + 1],
                     c[r * 4 + 2], c[r * 4 + 3], what);
            file << line;
        }
        snprintf(line, sizeof(line), "cascade count (c42.x as int): %d\n", ci[42 * 4]);
        file << line;
        const float size = c[40 * 4];
        const auto *grid = reinterpret_cast<const float *>(data + kDebugRegionShadowGrid + 16);
        const bool have_grid = region_present(data, kDebugRegionShadowGrid);
        for (int k = 0; k < 4; ++k)
        {
            const float *m = c + k * 5 * 4;
            const float u_per_m = std::sqrt(m[0] * m[0] + m[1] * m[1] + m[2] * m[2]);
            const float v_per_m = std::sqrt(m[4] * m[4] + m[5] * m[5] + m[6] * m[6]);
            snprintf(line, sizeof(line),
                     "\ncascade %d: %.4g m per texel (u), %.4g (v); covers %.0f x %.0f m; camera at uv (%.4f, %.4f), "
                     "depth %.6g\n",
                     k, size > 0 && u_per_m > 0 ? 1.0f / (u_per_m * size) : 0.0f,
                     size > 0 && v_per_m > 0 ? 1.0f / (v_per_m * size) : 0.0f, u_per_m > 0 ? 1.0f / u_per_m : 0.0f,
                     v_per_m > 0 ? 1.0f / v_per_m : 0.0f, m[3], m[7], m[11]);
            file << line;
            if (!have_grid)
                continue;
            snprintf(line, sizeof(line), "depth grid, %u x %u, 6 m apart (at least 1 texel), centred on the camera:\n",
                     kShadowGrid, kShadowGrid);
            file << line;
            for (uint32_t j = 0; j < kShadowGrid; ++j)
            {
                std::string row;
                for (uint32_t i = 0; i < kShadowGrid; ++i)
                {
                    snprintf(line, sizeof(line), " %9.6f", grid[k * kShadowGrid * kShadowGrid + j * kShadowGrid + i]);
                    row += line;
                }
                file << row << "\n";
            }
        }
        // whole cascades and the screen's sun visibility, as raw float32 files
        // beside this one (tools/shadow_capture_view.py renders them)
        if (region_present(data, kDebugRegionShadowImage))
        {
            const fs::path path = dir / (std::to_string(g_capture_id) + "_shadow_maps.f32");
            std::ofstream bin(path, std::ios::binary);
            bin.write(reinterpret_cast<const char *>(data + kDebugRegionShadowImage + 16),
                      4 * kShadowImage * kShadowImage * 8);
            snprintf(line, sizeof(line), "\nshadow-map images: %s (4 cascades x %u x %u x float32 (max, smallest "
                     "non-empty depth) over %u x %u texels each; 0 = empty)\n", path.filename().string().c_str(),
                     kShadowImage, kShadowImage, uint32_t(size) / kShadowImage, uint32_t(size) / kShadowImage);
            file << line;
        }
        else
        {
            file << "\nshadow-map images: not captured\n";
        }
        const uint64_t groups = dispatch_groups("ch_deferred_shadows");
        const uint32_t width = std::min(uint32_t(groups) * 8 / kShadowMaskStep, kShadowMaskStride);
        const uint32_t height = std::min(uint32_t(groups >> 32) * 8 / kShadowMaskStep, kShadowMaskRows);
        if (region_present(data, kDebugRegionShadowMask) && width > 0 && height > 0)
        {
            const fs::path path = dir / (std::to_string(g_capture_id) + "_shadow_mask.f32");
            std::ofstream bin(path, std::ios::binary);
            for (uint32_t j = 0; j < height; ++j)
                bin.write(reinterpret_cast<const char *>(data + kDebugRegionShadowMask + 16 + 4 * j * kShadowMaskStride),
                          4 * width);
            snprintf(line, sizeof(line), "screen sun visibility: %s (%u x %u float32, every %uth pixel of %u x %u "
                     "threads)\n", path.filename().string().c_str(), width, height, kShadowMaskStep,
                     uint32_t(groups) * 8, uint32_t(groups >> 32) * 8);
            file << line;
        }
        else
        {
            file << "screen sun visibility: not captured\n";
        }
    }
    const weather::AircraftShadow aircraft = weather::aircraft_shadow();
    snprintf(line, sizeof(line), "\nAircraft (SimConnect): %s, heading - sun azimuth %.1f deg, bank %.1f deg, "
             "span %.1f m\n", !aircraft.valid ? "no data" : aircraft.cockpit ? "cockpit view" : "not in the cockpit view",
             aircraft.heading_from_sun * 57.29578f, aircraft.bank * 57.29578f, aircraft.span_m);
    file << line;
    std::vector<std::string> order;
    {
        const std::lock_guard lock(g_seen_mutex);
        order = g_capture_order;
    }
    file << "\nWatched passes in the order they ran while armed (first 400; repeats collapsed):\n";
    std::string last;
    int repeat = 0;
    for (size_t i = 0; i <= order.size(); ++i)
    {
        if (i < order.size() && order[i] == last)
        {
            ++repeat;
            continue;
        }
        if (!last.empty())
            file << "  " << last << (repeat > 1 ? " x" + std::to_string(repeat) : std::string()) << "\n";
        if (i < order.size())
        {
            last = order[i];
            repeat = 1;
        }
    }
}

// The fog record for see-through surfaces (kFogRegion), as the readback has it.
void write_fog_record(std::ofstream &file, const uint8_t *data)
{
    file << "\nFog for see-through surfaces (the cloud renderer's first march step at 4 screen points; frame "
         << (g_frame.load() & 0xFFFF) << " now):\n";
    for (uint32_t p = 0; p < kFogPoints; ++p)
    {
        const auto *f = reinterpret_cast<const float *>(data + kFogRegion + kFogPointBytes * p);
        uint32_t stamp;
        std::memcpy(&stamp, data + kFogRegion + kFogPointBytes * p + 16, sizeof(stamp));
        char line[200];
        if ((stamp & 0x10000) == 0)
            snprintf(line, sizeof(line), "  point %u: not written (no cloud there yet)\n", p);
        else
            snprintf(line, sizeof(line),
                     "  point %u: extinction %.4g /m (visibility %.0f m), radiance %.4g %.4g %.4g, frame %u\n", p,
                     f[0], f[0] > 0.0f ? 3.0f / f[0] : 0.0f, f[1], f[2], f[3], stamp & 0xFFFF);
        file << line;
    }
    // the merge's factor from the clouds' colour to the scene's (patch_dxil.py FOG_SCALE)
    float scale;
    uint32_t stamp;
    std::memcpy(&scale, data + kFogScale, sizeof(scale));
    std::memcpy(&stamp, data + kFogScale + 4, sizeof(stamp));
    char line[200];
    if (stamp & 0x10000)
        snprintf(line, sizeof(line), "  the merge's factor to the scene: %.6g, frame %u\n", scale, stamp & 0xFFFF);
    else
        snprintf(line, sizeof(line), "  the merge's factor to the scene: not written\n");
    file << line;
    // the merge's fog colour grid: its range, and the cells that aren't finite
    const auto *cells = reinterpret_cast<const float *>(data + kFogGrid);
    uint32_t bad = 0, cloudy = 0, finite = 0;
    float lo = 1e30f, hi = -1e30f, alpha_sum = 0.0f;
    for (uint32_t i = 0; i < kFogGridX * kFogGridY; ++i)
    {
        const float *c = cells + 4 * i;
        if (!std::isfinite(c[0]) || !std::isfinite(c[1]) || !std::isfinite(c[2]) || !std::isfinite(c[3]))
        {
            ++bad;
            continue;
        }
        ++finite;
        alpha_sum += c[3];
        if (c[3] < 0.05f)
            continue;
        ++cloudy;
        lo = std::min({lo, c[0], c[1], c[2]});
        hi = std::max({hi, c[0], c[1], c[2]});
    }
    snprintf(line, sizeof(line),
             "  the merge's fog colour grid (%ux%u): %u cell(s) not finite, %u with cloud enough (alpha >= 0.05), "
             "colour %.4g .. %.4g, mean alpha %.3f\n",
             kFogGridX, kFogGridY, bad, cloudy, cloudy ? lo : 0.0f, cloudy ? hi : 0.0f,
             finite ? alpha_sum / float(finite) : 0.0f);
    file << line;
    for (const auto &[x, y] : {std::pair{4u, 3u}, std::pair{27u, 3u}, std::pair{16u, 9u}, std::pair{4u, 14u},
                               std::pair{27u, 14u}})
    {
        const float *c = cells + 4 * (y * kFogGridX + x);
        snprintf(line, sizeof(line), "    cell (%u, %u): colour %.4g %.4g %.4g, alpha %.3f\n", x, y, c[0], c[1],
                 c[2], c[3]);
        file << line;
    }
}

// The light list's capture (kLightListRegion) as <id>_lights.f32.
void write_light_list(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    file << "\nThe sim's light list (cs_ApplyLights' CBufferLightList_Z)";
    if (!region_present(data, kLightListRegion))
    {
        file << ": not captured (a developer build's cs_ApplyLights, run while armed)\n";
        return;
    }
    const auto *h = reinterpret_cast<const uint32_t *>(data + kLightListRegion);
    const fs::path path = dir / (std::to_string(g_capture_id) + "_lights.f32");
    std::ofstream(path, std::ios::binary).write(reinterpret_cast<const char *>(data + kLightListRegion), kLightListBytes);
    char line[256];
    snprintf(line, sizeof(line), ": %s, %u lights (view with tools/light_list_view.py)\n",
             path.filename().string().c_str(), h[1]);
    file << line;
}

// The glow map's state for a capture: <id>_glow_map.bin (kGlowRegion as it is) and the anchor's words.
void write_glow_map(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    uint32_t header[16], anchor[4];
    std::memcpy(header, data + kGlowRegion, sizeof(header));
    std::memcpy(anchor, data + kLightAnchor, sizeof(anchor));
    file << "\nThe airport glow map";
    if (header[0] != glow_map::kMagic)
    {
        file << ": none uploaded (developers: C49 > 0, airport lights drawn)\n";
        return;
    }
    const fs::path path = dir / (std::to_string(g_capture_id) + "_glow_map.bin");
    std::ofstream(path, std::ios::binary).write(reinterpret_cast<const char *>(data + kGlowRegion), kGlowBytes);
    // (its lattice as the merge last read it, kGlowLatticeRegion: tools/test_glow_lattice.py's layout)
    std::ofstream(dir / (std::to_string(g_capture_id) + "_glow_lattice.bin"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kGlowLatticeRegion), kGlowLatticeBytes);
    float strength, now[3], built[3];
    std::memcpy(&strength, &header[2], 4);
    std::memcpy(now, anchor, 12);
    std::memcpy(built, &header[12], 12);
    char line[400];
    snprintf(line, sizeof(line), ": %s, serial %u, strength %g; the anchor at the read %.1f %.1f %.1f, now %.1f %.1f "
             "%.1f (serial %u, frame %u; this frame %u)\n", path.filename().string().c_str(), header[1], double(strength),
             double(built[0]), double(built[1]), double(built[2]), double(now[0]), double(now[1]), double(now[2]),
             anchor[3] >> 16, anchor[3] & 0xFFFFu, uint32_t(g_frame.load(std::memory_order_relaxed)) & 0xFFFFu);
    file << line;
}

// The sim's light points (kLightPointRegion) as <id>_light_points.bin: this capture's records, in the order of their
// slots' count (word 1).
void write_light_points(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    const auto *words = reinterpret_cast<const uint32_t *>(data + kLightPointRegion);
    const uint32_t stamp = g_capture_stamp.load(), record_words = kLightPointBytes / 4;
    std::vector<uint32_t> slots;
    for (uint32_t s = 1; s <= kLightPointSlots; ++s)
        if (words[s * record_words] == stamp)
            slots.push_back(s);
    file << "\nThe sim's light points (vh_billboard_lights, vh_macro_lights)";
    if (slots.empty())
    {
        file << ": not captured (a developer build's vertex shaders, drawn while armed)\n";
        return;
    }
    std::sort(slots.begin(), slots.end(), [&](uint32_t a, uint32_t b) {
        return words[a * record_words + 1] < words[b * record_words + 1];
    });
    const fs::path path = dir / (std::to_string(g_capture_id) + "_light_points.bin");
    std::ofstream out(path, std::ios::binary);
    for (const uint32_t s : slots)
        out.write(reinterpret_cast<const char *>(words + s * record_words), kLightPointBytes);
    const uint32_t first = words[slots.front() * record_words + 1], last = words[slots.back() * record_words + 1];
    char line[320];
    snprintf(line, sizeof(line), ": %s, %zu records of %u bytes, counts %u to %u%s (view with "
             "tools/light_points_view.py)\n", path.filename().string().c_str(), slots.size(), kLightPointBytes, first,
             last, last - first + 1 > slots.size() ? ": MORE WRITTEN THAN KEPT" : "");
    file << line;
}

// The in-cloud fog's field as <id>_fog_field.bin (per lattice point float m, then tag + 1 << 25 | count << 20 | sum,
// then the m of the 8 points of the cube it is the low corner of, a byte each).
void write_fog_field(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    const auto *cell = reinterpret_cast<const uint32_t *>(data + kFogFieldRegion);
    uint32_t written = 0, first = 0, cloudy = 0;
    for (uint32_t i = 0; i < kFogFieldBytes / 16; ++i)
    {
        float m;
        std::memcpy(&m, &cell[4 * i], sizeof(m));
        written += (cell[4 * i + 1] >> 25) != 0;
        first += m < 0.0f;
        cloudy += m > 0.5f;
    }
    if (written == 0)
    {
        file << "The in-cloud fog's field: not written (the clouds' density off, or no march this frame)\n";
        return;
    }
    const std::string id = std::to_string(g_capture_id);
    std::ofstream(dir / (id + "_fog_field.bin"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kFogFieldRegion), kFogFieldBytes);
    char line[256];
    snprintf(line, sizeof(line), "The in-cloud fog's field: %s_fog_field.bin, %u of %u points written, %u in their "
             "first samples, %u more than half in cloud\n", id.c_str(), written, kFogFieldBytes / 16, first, cloudy);
    file << line;
}

// The aircraft lights in cloud's lamps and fog profile (written every frame while g_own_lights) as <id>_lamps_raw.f32
// (the copy: every light the mod stands in for), <id>_lamps.f32 (the tracer's: the lamps the merge lights the fog
// with) and <id>_fog_profile.f32.
void write_own_lights(std::ofstream &file, const uint8_t *data, const fs::path &dir)
{
    const auto *raw = reinterpret_cast<const uint32_t *>(data + kLampRawRegion);
    const auto *h = reinterpret_cast<const uint32_t *>(data + kLampRegion);
    if (!(raw[0] & 0x10000))
    {
        file << "The aircraft lights in cloud: no lamps written (C39 off, or an older cs_ApplyLights)\n";
        return;
    }
    const std::string id = std::to_string(g_capture_id);
    std::ofstream(dir / (id + "_lamps_raw.f32"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kLampRawRegion), kLampRawBytes);
    std::ofstream(dir / (id + "_lamps.f32"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kLampRegion), kLampBytes);
    std::ofstream(dir / (id + "_lamp_frames.f32"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kLampFrameRegion), kLampFrameBytes);
    std::ofstream(dir / (id + "_fog_profile.f32"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kFogProfileRegion), kFogProfileBytes);
    std::ofstream(dir / (id + "_lamp_shadows.bin"), std::ios::binary)
        .write(reinterpret_cast<const char *>(data + kLampShadowRegion), kLampShadowBytes);
    const auto *sh = reinterpret_cast<const uint32_t *>(data + kLampShadowRegion);
    char line[480];
    snprintf(line, sizeof(line), "The aircraft lights in cloud: %s_lamps_raw.f32, %u candidates, frame %u (now %u); "
             "%s_lamps.f32, %u lamps, frame %u; %s_fog_profile.f32; %s_lamp_shadows.bin, %s, %u maps of frame %u from "
             "the copy of frame %u, their frames in %s_lamp_frames.f32 (tools/lamp_shadow_view.py)\n", id.c_str(),
             raw[1], raw[0] & 0xFFFF, unsigned(g_frame.load(std::memory_order_relaxed) & 0xFFFF), id.c_str(),
             (h[0] & kLampStampBit) ? h[1] : 0, h[0] & 0xFFFF, id.c_str(), id.c_str(),
             (sh[0] & 0x10000) ? "traced" : "not traced (no TLAS?)", sh[2], sh[0] & 0xFFFF, sh[1] & 0xFFFF, id.c_str());
    file << line;
}

void write_capture(const uint8_t *data)
{
    const fs::path dir = g_data_dir / "logs" / "captures";
    std::error_code ec;
    fs::create_directories(dir, ec);
    const fs::path path = dir / (std::to_string(g_capture_id) + "_sky_atmosphere.txt");
    std::ofstream file(path);
    file << "StructSkyAtmosphereConstant_Z as seen by ch_transmittance_lut, capture " << g_capture_id
         << ", frame " << g_frame.load() << "\n\n";
    char line[200];
    const auto *regs = reinterpret_cast<const float *>(data + kDebugRegionSkyAtmosphere + 16);
    for (int r = 0; r < 13; ++r)
        for (int c = 0; c < 4; ++c)
        {
            snprintf(line, sizeof(line), "c%-2d.%c  %16.9g  %s\n", r, "xyzw"[c], regs[r * 4 + c],
                     kSkyAtmosphereNames[r][c]);
            file << line;
        }

    file << "\nCamera-volume constants as seen by ch_camera_volume";
    if (region_present(data, kDebugRegionCamera))
    {
        file << "\n\n";
        const auto *cam = reinterpret_cast<const float *>(data + kDebugRegionCamera + 16);
        for (int r = 0; r < 16; ++r)
        {
            snprintf(line, sizeof(line), "%-12.12s %14.7g %14.7g %14.7g %14.7g   %s\n", kCameraRegisterNames[r],
                     cam[r * 4], cam[r * 4 + 1], cam[r * 4 + 2], cam[r * 4 + 3], kCameraRegisterNames[r] + 13);
            file << line;
        }
    }
    else
    {
        file << ": not captured (pass didn't run while armed)\n";
    }

    file << "\nWeather radar as seen by ph_rain_radar_horz";
    if (region_present(data, kDebugRegionRadar))
    {
        file << "\n\n";
        const auto *f = reinterpret_cast<const float *>(data + kDebugRegionRadar + 16);
        const auto *u = reinterpret_cast<const uint32_t *>(data + kDebugRegionRadar + 16);
        for (uint32_t r = 0; r < kRadarRegisters; ++r)
        {
            if (r >= 16 && r <= 19)  // texture sizes
                snprintf(line, sizeof(line), "%-12.12s %14u %14u %14u %14u   %s\n", kRadarRegisterNames[r],
                         u[r * 4], u[r * 4 + 1], u[r * 4 + 2], u[r * 4 + 3], kRadarRegisterNames[r] + 13);
            else
                snprintf(line, sizeof(line), "%-12.12s %14.7g %14.7g %14.7g %14.7g   %s\n", kRadarRegisterNames[r],
                         f[r * 4], f[r * 4 + 1], f[r * 4 + 2], f[r * 4 + 3], kRadarRegisterNames[r] + 13);
            file << line;
        }
    }
    else
    {
        file << ": not captured (radar not drawn while armed)\n";
    }
    std::array<float, kTunableCount> radar, ini;
    {
        const std::shared_lock lock(g_mutex);
        radar = g_effective_radar_tunables;
        ini = g_radar_tunables;
    }
    file << "\nRadar parameters pushed (R0..R13):";
    for (size_t i = 0; i < radar.size(); ++i)
    {
        snprintf(line, sizeof(line), " R%zu=%g", i, radar[i]);
        file << line;
    }
    file << (ini[4] <= 0.0f ? "\n(R4 = 0 in tunables.ini: freezing level from the METAR temperature, see weather.log)\n"
                            : "\n(R4 fixed in tunables.ini)\n");
    if (const weather::AircraftRadar aircraft = weather::aircraft_radar(); aircraft.valid)
    {
        snprintf(line, sizeof(line), "(R2 = PMDG 737 tilt knob %.1f -> %+.1f deg, plus R2 = %g from tunables.ini)\n",
                 aircraft.tilt_position, aircraft.tilt_deg, ini[2]);
        file << line;
    }
    else
    {
        file << "(R2 from tunables.ini only: not a PMDG 737, or its tilt knob not read yet)\n";
    }
    write_shadow_capture(file, data, dir);
    write_output_captures(file, data, dir);
    write_shadow_window(file, data, dir);
    write_global_dump(file, data, dir);
    write_fog_record(file, data);
    write_cloud_capture(file, data, dir);
    write_light_list(file, data, dir);
    write_own_lights(file, data, dir);
    write_fog_field(file, data, dir);
    write_light_points(file, data, dir);
    write_glow_map(file, data, dir);
    event(reshade::log::level::info, "capture " + std::to_string(g_capture_id) + " written: " + path.string());
}

// The capture's screenshot as <id>_screen.jpg (screen_shot.h): the back buffer copied with the debug buffer whose
// data write_capture has just written, so the same frame; the JPEG on a thread of its own.
void save_capture_screen(device *dev)
{
    screen_shot::Image image = g_screen_grabber.read(dev);
    const std::string id = std::to_string(g_capture_id);
    if (image.empty())
    {
        event(reshade::log::level::warning, "capture " + id + ": no screenshot (" + image.why + ")");
        return;
    }
    const fs::path path = g_data_dir / "logs" / "captures" / (id + "_screen.jpg");
    screen_shot::save_jpeg_async(std::move(image), path, [id](bool ok, const std::string &what) {
        event(ok ? reshade::log::level::info : reshade::log::level::warning,
              "capture " + id + (ok ? ": screenshot " : ": screenshot not saved: ") + what);
    });
}

// Runs once per present while armed: read back the previous copy (once it is
// old enough), finish if it carries this capture's stamp, otherwise copy again.
void advance_capture(effect_runtime *runtime, uint64_t frame)
{
    if (g_capture.load() != Capture::armed)
        return;

    if (g_capture_copy_pending)
    {
        if (frame - g_capture_copied_at < kCaptureLatencyFrames)
            return;
        g_capture_copy_pending = false;

        device *dev = runtime->get_device();
        void *mapped = nullptr;
        bool ok = false;
        if (dev->map_buffer_region(g_readback, 0, kDebugBufferSize, map_access::read_only, &mapped) && mapped)
        {
            const auto *header = static_cast<const uint32_t *>(mapped);
            const auto *data = static_cast<const uint8_t *>(mapped);
            // While the radar replica is drawing (or the radar armed this capture),
            // wait a while for its region too. The radar draws intermittently at first.
            const bool radar_done = region_present(data, kDebugRegionRadar) ||
                                    (g_capture_radar_draws.load() == 0 && !g_capture_wants_radar) ||
                                    frame - g_capture_armed_at > kCaptureRadarWaitFrames;
            // The weather volume is rebuilt only every ~25 frames: wait a while for it too.
            const bool cloud_done = region_present(data, kCloudGenRegion) ||
                                    frame - g_capture_armed_at > kCaptureCloudWaitFrames;
            ok = header[0] == kDebugMagic && header[1] == g_capture_stamp.load() &&
                 region_present(data, kDebugRegionSkyAtmosphere) && radar_done && cloud_done;
            if (ok)
                write_capture(static_cast<const uint8_t *>(mapped));
            dev->unmap_buffer_region(g_readback);
        }
        if (ok)
        {
            save_capture_screen(dev);
            g_capture = Capture::idle;
            return;
        }
    }

    if (frame - g_capture_armed_at > kCaptureTimeoutFrames)
    {
        const uint32_t dispatches = g_capture_dispatches.load();
        std::string why;
        if (!g_enabled)
            why = "replacements are OFF (Ctrl+Shift+F9)";
        else if (dispatches == 0)
            why = "no replaced pass ran while armed";
        else
            why = "replaced passes ran " + std::to_string(dispatches) + " times but no debug data arrived";
        event(reshade::log::level::warning, "capture " + std::to_string(g_capture_id) + " gave up: " + why);
        g_capture = Capture::idle;
        return;
    }

    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_source);
    cmd->copy_buffer_region(g_debug_buffer, 0, g_readback, 0, kDebugBufferSize);
    cmd->barrier(g_debug_buffer, resource_usage::copy_source, resource_usage::unordered_access);
    g_screen_grabber.copy(runtime, cmd);  // (the same frame's picture, read only if this copy is the one written)
    queue->flush_immediate_command_list();
    g_capture_copied_at = frame;
    g_capture_copy_pending = true;
}

// ---- The airport glow map (ground lighting; developers; addon/src/glow_map.h, tools/patch_dxil.py GLOW_*). While
// C49 > 0: every kGlowReadSeconds the airport list's vertex shaders write their lights' records for one rendered frame
// (kLightReadBit), the region is copied back, and a worker thread makes the lights of them; when they have changed,
// or the camera is kGlowRecentreM from the map's middle, it builds the map anew around the camera and packs it;
// the present thread uploads it to kGlowRegion and sets kGroundGlowBit: the merge lights the fog from it, the
// anchor light's vertex shader writes its place every frame (the map stays on the ground).
constexpr double kGlowReadSeconds = 5.0;
constexpr float kGlowRecentreM = 500.0f, kGlowChangedShare = 0.03f;
constexpr float kGlowAnchorFarM = 1000.0f;  // a new map with its anchor light farther than this takes the nearest
constexpr int kGlowEmptyReads = 5;  // reads without a light before the glow goes
constexpr double kGlowUnsettledSeconds = 1.0;  // the next read, while two reads don't agree yet
constexpr uint64_t kGlowReadPatience = 600;    // presents to wait for the rendered frame (none in a menu)
constexpr uint64_t kGlowCopyAfterFrames = 4;

struct GlowJob
{
    bool lights = false, changed = false, agreed = false;
    size_t count = 0, old_count = 0;
    size_t map_count = 0;  // the airport lights in the map (count: this read's)
    double ms = 0.0;
    uint64_t print = 0;
    uint32_t serial = 0;
    float strength = 0.0f, moved = 0.0f, lamps = 1.0f;
    std::array<float, glow_map::kClasses> levels{1.0f, 1.0f, 1.0f};
    size_t lamp_count = 0;
    glow_map::Light anchor{};
    std::vector<uint32_t> words;
    const char *why = "";
    uint32_t last_count = 0;  // the newest record's running count this read found (0: none)
};
struct GlowState  // (the present thread's)
{
    enum class Step { idle, armed, copied, building } step = Step::idle;
    uint64_t at = 0, read_frame = 0, read_render = 0;
    uint32_t last_count = 0;   // the newest record's running count, of the reads so far
    size_t read_lights = 0;    // the read before's lights
    bool settled = false;      // the last two reads agreed
    std::chrono::steady_clock::time_point last_read{};
    bool read_once = false, have = false, told_none = false;
    int empty_reads = 0;
    size_t count = 0, lamp_count = 0;
    uint32_t serial = 0;
    float strength = 0.0f, lamps = 1.0f;
    std::array<float, glow_map::kClasses> levels{1.0f, 1.0f, 1.0f};  // the lights' levels of the last map
    glow_map::Light anchor{};
    bool mapped = false;  // the readback is mapped: the build thread reads the records from it
    std::future<GlowJob> job;
} g_glow;

GlowJob build_glow_map(std::vector<uint32_t> records, int frame0, int frames, uint32_t after, size_t read_before,
                       bool have, size_t count, uint32_t serial,
                       float old_strength, glow_map::Light old_anchor, float strength, float old_lamps, float lamps,
                       size_t old_lamp_count, std::array<float, glow_map::kClasses> levels)
{
    static glow_map::LampMemory memory;  // (one job at a time: the present thread waits for it)
    // The last map, to take lamps the sim shows later without building it anew: its anchor's place when it was
    // built, how many of the memory's lamps are in it, and the memory's epoch then
    static glow_map::Map kept;
    static glow_map::Light kept_anchor{};
    static size_t kept_lamps = 0;
    static uint32_t kept_epoch = 0;
    static bool kept_ok = false;
    // (the lights' levels are in the map's airport lights: other levels, a whole new map)
    static std::array<float, glow_map::kClasses> built_levels{1.0f, 1.0f, 1.0f};
    const bool relevelled = levels != built_levels;
    if (relevelled)
        kept_ok = false;
    GlowJob job;
    job.levels = levels;
    const auto t0 = std::chrono::steady_clock::now();
    // (the airport list's lights, all drawn every frame: they decide. The lamps the sim draws only in or near the
    // view: the read's go to the memory)
    std::vector<glow_map::Light> lights =
        glow_map::lights_from_records(records.data(), records.size() / glow_map::kRecordWords, frame0, frames, after, lamps,
                                      levels.data());
    const auto first_lamp = std::stable_partition(lights.begin(), lights.end(), glow_map::has_key);
    const std::vector<glow_map::Light> read_lamps(first_lamp, lights.end());
    lights.erase(first_lamp, lights.end());
    job.count = lights.size();
    job.lamp_count = old_lamp_count;
    job.lamps = lamps;
    if (lamps != old_lamps || !have)
        memory.clear();
    std::vector<glow_map::Light> all_lamps;
    job.old_count = count;
    job.lights = !lights.empty();
    job.strength = strength;
    if (!job.lights)
        return job;
    // A map only of lights two reads running agree on (a read may still catch a part of the list)
    const size_t apart = job.count > read_before ? job.count - read_before : read_before - job.count;
    job.agreed = read_before > 0 && float(apart) <= kGlowChangedShare * float(read_before);
    if (!job.agreed)
        return job;
    const glow_map::Light *anchor = nullptr, *before = nullptr;
    if (have)
    {
        // While the anchor is there: the same anchor and serial (its place stays valid through an upload: no frame
        // without glow), and a new map only when the camera has left the old one's middle, the strength has
        // changed, or the lights are clearly others (their number by kGlowChangedShare: the list isn't the same to
        // the light from read to read, the sim moves some by centimetres and the reach's edge moves with the camera)
        anchor = glow_map::find_key(lights, old_anchor.key);
        if (anchor != nullptr)
        {
            job.moved = std::hypot(old_anchor.place[0] - anchor->place[0], old_anchor.place[2] - anchor->place[2]);
            const size_t more = lights.size() > count ? lights.size() - count : count - lights.size();
            all_lamps = memory.merge(read_lamps, anchor->place);
            job.lamp_count = all_lamps.size();
            const size_t more_lamps = all_lamps.size() > old_lamp_count ? all_lamps.size() - old_lamp_count : old_lamp_count - all_lamps.size();
            const bool other_lights = float(more) > kGlowChangedShare * float(std::max(count, size_t(1)));
            const bool others = other_lights ||
                                float(more_lamps) > kGlowChangedShare * float(std::max(old_lamp_count, size_t(30)));
            const bool set = strength != old_strength || lamps != old_lamps;
            if (job.moved < kGlowRecentreM && !set && !others && !relevelled)
                return job;
            job.serial = serial;
            job.why = relevelled ? "the lights' levels changed" : set ? "the strength changed" : others ? "the lights changed"
                                                                                                      : "the camera moved";
            // (17 Dec: the lamps come in as the camera turns, a few hundred a read, and each time the whole map
            // was built anew, 2.6-4.5 s of 9700 lights at Lyon. The map is the same where it stands, with the
            // same airport lights and every lamp it had: the new lamps are added to it, and a new strength is
            // only its header's)
            if (kept_ok && job.moved < kGlowRecentreM && !other_lights && lamps == old_lamps &&
                kept_epoch == memory.epoch && kept_lamps <= all_lamps.size() &&
                std::memcmp(kept_anchor.key, old_anchor.key, sizeof kept_anchor.key) == 0)
            {
                std::vector<glow_map::Light> more_lamps_now(all_lamps.begin() + ptrdiff_t(kept_lamps), all_lamps.end());
                for (glow_map::Light &l : more_lamps_now)  // (into the map's frame: by the anchor's place then)
                    for (int c = 0; c < 3; ++c)
                        l.place[c] += kept_anchor.place[c] - anchor->place[c];
                glow_map::splat(more_lamps_now, kept);
                kept_lamps = all_lamps.size();
                job.why = set ? "the strength changed" : "more lamps, added";
                job.map_count = count;
                job.anchor = kept_anchor;
                job.words = glow_map::pack(kept, job.serial, strength, kept_anchor);
                job.changed = true;
                job.ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
                return job;
            }
            // (16 Dec: the anchor stayed the same light while the map followed the camera, 2.9 km behind it and
            // then out of the sim's drawn lights: no glow until the next map. A nearer one, the old one's place
            // kept in the header until the new one has written its own: no frame without glow)
            if (std::hypot(anchor->place[0], anchor->place[2]) > kGlowAnchorFarM)
                if (const glow_map::Light *near_one = glow_map::pick_anchor(lights);
                    near_one != nullptr && near_one != anchor)
                {
                    const float d[3] = {anchor->place[0] - near_one->place[0], anchor->place[1] - near_one->place[1],
                                        anchor->place[2] - near_one->place[2]};
                    memory.shift(d);
                    before = anchor;
                    anchor = near_one;
                    job.serial = serial % 65535u + 1u;
                    job.why = "a nearer anchor light";
                }
        }
    }
    if (anchor == nullptr)
    {
        anchor = glow_map::pick_anchor(lights);
        job.serial = serial % 65535u + 1u;  // (1 to 65535: the anchor's mark holds 16 bits, 0 is no map)
        job.why = have ? "the anchor light is gone" : "the first";
    }
    if (anchor == nullptr)
    {
        job.lights = false;
        job.why = "no light the vertex shader can tell from the others";
        return job;
    }
    if (before == nullptr && (!have || glow_map::find_key(lights, old_anchor.key) == nullptr))
    {
        memory.clear();  // (another reference: the old one isn't in this read)
        all_lamps = memory.merge(read_lamps, anchor->place);
        job.lamp_count = all_lamps.size();
    }
    std::vector<glow_map::Light> all = lights;
    all.insert(all.end(), all_lamps.begin(), all_lamps.end());
    // (a whole map: shared among a few threads, the sim keeps most of the cores)
    const unsigned cores = std::thread::hardware_concurrency();
    glow_map::build(all, 0.0f, 0.0f, kept, cores >= 12 ? 4 : cores >= 6 ? 2 : 1);
    built_levels = levels;
    kept_anchor = *anchor;
    kept_lamps = all_lamps.size();
    kept_epoch = memory.epoch;
    kept_ok = true;
    job.map_count = lights.size();
    job.anchor = *anchor;
    job.words = glow_map::pack(kept, job.serial, strength, *anchor, before, serial);
    job.changed = true;
    job.ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    return job;
}

// The build thread's whole job: this read's airport and lamp records out of the mapped readback (a few thousand to
// 20000 of the 65535 slots; 8 MB walked: 3 ms a read on the present thread at a large airport, 17 Dec), then the
// map. The readback stays mapped until the present thread has the job back; no copy into it meanwhile.
GlowJob read_and_build_glow_map(const uint32_t *words, uint32_t frame0, uint32_t window, uint32_t after, size_t read_before,
                                bool have, size_t count, uint32_t serial,
                                float old_strength, glow_map::Light old_anchor, float strength, float old_lamps, float lamps,
                                size_t old_lamp_count, std::array<float, glow_map::kClasses> levels)
{
    std::vector<uint32_t> records;
    records.reserve(size_t(24000) * glow_map::kRecordWords);
    uint32_t last = 0;
    for (uint32_t s = 1; s <= kLightPointSlots; ++s)
    {
        const uint32_t *r = words + size_t(s) * glow_map::kRecordWords;
        if ((glow_map::is_airport_kind(r[glow_map::kWordKind]) || glow_map::is_lamp_kind(r[glow_map::kWordKind])) &&
            ((r[glow_map::kWordFrame] - frame0) & 0xFFFFu) < window && r[glow_map::kWordCount] > after)
        {
            records.insert(records.end(), r, r + glow_map::kRecordWords);
            last = std::max(last, r[glow_map::kWordCount]);
        }
    }
    GlowJob job = build_glow_map(std::move(records), int(frame0), int(window), after, read_before, have, count, serial,
                                 old_strength, old_anchor, strength, old_lamps, lamps, old_lamp_count, levels);
    job.last_count = last;
    return job;
}

void advance_ground_glow(effect_runtime *runtime, uint64_t frame)
{
    using Step = GlowState::Step;
    const float strength = g_light_fog.load(std::memory_order_relaxed) ? g_glow_strength.load(std::memory_order_relaxed) : 0.0f;
    const float lamps = g_glow_lamps.load(std::memory_order_relaxed);
    std::array<float, glow_map::kClasses> levels;
    for (int c = 0; c < glow_map::kClasses; ++c)
        levels[size_t(c)] = g_light_now[c].load(std::memory_order_relaxed);
    const bool can = strength > 0.0f && g_debug_buffer.handle != 0 && g_glow_upload.handle != 0 &&
                     g_glow_readback.handle != 0;
    device *dev = runtime->get_device();
    if (g_glow.step == Step::idle)
    {
        if (!can)
        {
            g_glow_on.store(false, std::memory_order_relaxed);
            g_glow.have = false;  // (back on: a new map)
            return;
        }
        const auto now = std::chrono::steady_clock::now();
        if (g_glow.read_once && strength == g_glow.strength && lamps == g_glow.lamps && levels == g_glow.levels && std::chrono::duration<double>(now - g_glow.last_read).count() <
                                                                   (g_glow.settled ? kGlowReadSeconds : kGlowUnsettledSeconds))
            return;
        g_glow.read_once = true;
        g_glow.last_read = now;
        g_glow.read_frame = frame;
        g_glow.read_render = g_rendered_frames.load(std::memory_order_relaxed) + 1;
        g_glow_read_frame.store(g_glow.read_render, std::memory_order_relaxed);
        g_glow.step = Step::armed;
        return;
    }
    if (g_glow.step == Step::armed)
    {
        // (the read's frame over, and one more: its draws are on the queue before the copy)
        if (g_rendered_frames.load(std::memory_order_relaxed) < g_glow.read_render + 2)
        {
            if (frame - g_glow.read_frame > kGlowReadPatience)
            {
                g_glow_read_frame.store(~0ull, std::memory_order_relaxed);
                g_glow.step = Step::idle;
            }
            return;
        }
        g_glow_read_frame.store(~0ull, std::memory_order_relaxed);
        command_queue *queue = runtime->get_command_queue();
        command_list *cmd = queue->get_immediate_command_list();
        cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_source);
        cmd->copy_buffer_region(g_debug_buffer, kLightPointRegion, g_glow_readback, 0, kGlowReadbackBytes);
        cmd->barrier(g_debug_buffer, resource_usage::copy_source, resource_usage::unordered_access);
        queue->flush_immediate_command_list();
        g_glow.at = frame;
        g_glow.step = Step::copied;
        return;
    }
    if (g_glow.step == Step::copied)
    {
        if (frame - g_glow.at < kGlowCopyAfterFrames)
            return;
        g_glow.step = Step::idle;
        void *mapped = nullptr;
        if (!dev->map_buffer_region(g_glow_readback, 0, kGlowReadbackBytes, map_access::read_only, &mapped) || !mapped)
            return;
        // (the records are read on the build thread, from the readback mapped until its job is back)
        const uint32_t frame0 = uint32_t(g_glow.read_frame & 0xFFFF), after = g_glow.last_count;
        const uint32_t window = uint32_t(std::min<uint64_t>(g_glow.at - g_glow.read_frame + 1, 0xFFFF));
        g_glow.mapped = true;
        g_glow.job = std::async(std::launch::async, read_and_build_glow_map, static_cast<const uint32_t *>(mapped), frame0, window,
                                after, g_glow.read_lights, g_glow.have, g_glow.count, g_glow.serial, g_glow.strength, g_glow.anchor, strength,
                                g_glow.lamps, lamps, g_glow.have ? g_glow.lamp_count : size_t(0), levels);
        g_glow.step = Step::building;
        return;
    }
    if (g_glow.job.wait_for(std::chrono::seconds(0)) != std::future_status::ready)
        return;
    GlowJob job = g_glow.job.get();
    if (std::exchange(g_glow.mapped, false))
        dev->unmap_buffer_region(g_glow_readback);
    g_glow.last_count = std::max(g_glow.last_count, job.last_count);
    g_glow.step = Step::idle;
    g_glow.read_lights = job.count;
    g_glow.settled = job.agreed;
    if (job.agreed || !job.lights)
    {
        g_glow.strength = job.strength;
        g_glow.lamps = job.lamps;
        g_glow.levels = job.levels;
    }
    if (!job.lights)
    {
        // (no airport's lights in range, or by day: no glow; the map is built anew when they are back. One read
        // without them isn't that yet: the list may not have been drawn in its frames)
        if (job.why[0] == 0 && ++g_glow.empty_reads < kGlowEmptyReads)
            return;
        if (g_glow.have || !g_glow.told_none)
            event(reshade::log::level::info, std::string("ground glow: no map (") +
                  (job.why[0] ? job.why : "no airport lights drawn") + ")");
        g_glow.told_none = true;
        g_glow.have = false;
        g_glow_on.store(false, std::memory_order_relaxed);
        return;
    }
    g_glow.empty_reads = 0;
    if (!job.changed || !can)
        return;
    void *mapped = nullptr;
    if (job.words.size() * 4 != kGlowBytes ||
        !dev->map_buffer_region(g_glow_upload, 0, kGlowBytes, map_access::write_only, &mapped) || mapped == nullptr)
        return;
    std::memcpy(mapped, job.words.data(), kGlowBytes);
    dev->unmap_buffer_region(g_glow_upload);
    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_dest);
    cmd->copy_buffer_region(g_glow_upload, 0, g_debug_buffer, kGlowRegion, kGlowBytes);
    cmd->barrier(g_debug_buffer, resource_usage::copy_dest, resource_usage::unordered_access);
    queue->flush_immediate_command_list();
    g_glow.have = true;
    g_glow.told_none = false;
    g_glow.count = job.map_count;
    g_glow.lamp_count = job.lamp_count;
    g_glow.serial = job.serial;
    g_glow.anchor = job.anchor;
    g_glow_on.store(true, std::memory_order_relaxed);
    char line[256];
    snprintf(line, sizeof(line), "ground glow: a map of %zu lights, %zu of them lamps (%s; %zu before, the camera %.0f m on), built in %.0f ms, "
             "serial %u, strength %g, lamps %g, anchor at %.0f %.0f %.0f m", job.count + job.lamp_count, job.lamp_count, job.why, job.old_count, double(job.moved), job.ms, job.serial, double(job.strength), double(job.lamps),
             double(job.anchor.place[0]), double(job.anchor.place[1]), double(job.anchor.place[2]));
    // (a release: a new map's line only, not one for every few lamps added)
    if (g_developer || std::strncmp(job.why, "more lamps", 10) != 0)
        event(reshade::log::level::info, line);
}

// The airport lights' steps (developers, C60): each class's step by day or night and the visibility, as the FAA's
// tables set them (JO 7110.65 ch. 3 s. 4; "when requested" steps aren't used, and by day in good visibility, where
// a tower has the runway lights off, the lowest step it uses stays). The visibility: 3 / (the haze's extinction as
// drawn + the fog's at the camera, of the glow's last read; so the fog counts only with the glow on, C49).
// A step holds until the visibility is 10 % past its limit (no flapping at a limit); the levels move to their
// step's over about two seconds, in steps of 3 % (each is an upload, and a new glow map at the end).
// The fog at the camera for the lights' steps: the fog record (kFogRegion, 128 bytes) copied every kFogReadEvery
// presents and read kFogReadAfter presents later; only while the steps go by themselves (C60 = 1). The strongest of
// the record's points written in the last 300 presents (without fog there the record isn't written: 17 Dec,
// capture 1676, at 2000 a cleared night kept the fog's step for half a minute). The record is the cloud
// renderer's: without Mod Clouds there is none, and the steps go by the haze alone.
void read_fog_for_lights(effect_runtime *runtime, uint64_t frame)
{
    constexpr uint64_t kFogReadEvery = 180, kFogReadAfter = 6;
    static uint64_t copied_at = 0, copied_buffer = 0;
    static bool pending = false;
    if (g_light_mode.load(std::memory_order_relaxed) != 1 || g_debug_buffer.handle == 0 || g_fog_readback.handle == 0)
    {
        pending = false;
        g_fog_sigma_read.store(0.0f, std::memory_order_relaxed);
        return;
    }
    device *dev = runtime->get_device();
    if (pending && (copied_buffer != g_fog_readback.handle || frame - copied_at >= kFogReadAfter))
    {
        pending = false;
        void *mapped = nullptr;
        if (copied_buffer == g_fog_readback.handle &&
            dev->map_buffer_region(g_fog_readback, 0, kFogPoints * kFogPointBytes, map_access::read_only, &mapped) && mapped)
        {
            float sigma = 0.0f;
            const uint32_t now16 = uint32_t(g_frame.load(std::memory_order_relaxed) & 0xFFFF);
            for (uint32_t p = 0; p < kFogPoints; ++p)
            {
                const uint8_t *at = static_cast<const uint8_t *>(mapped) + p * kFogPointBytes;
                float s;
                uint32_t stamp;
                std::memcpy(&s, at, sizeof s);
                std::memcpy(&stamp, at + 16, sizeof stamp);
                if ((stamp & 0x10000u) != 0 && ((now16 - (stamp & 0xFFFFu)) & 0xFFFFu) < 300u && std::isfinite(s))
                    sigma = std::max(sigma, s);
            }
            dev->unmap_buffer_region(g_fog_readback);
            g_fog_sigma_read.store(sigma, std::memory_order_relaxed);
        }
        return;
    }
    if (pending || (copied_at != 0 && frame - copied_at < kFogReadEvery))
        return;
    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_source);
    cmd->copy_buffer_region(g_debug_buffer, kFogRegion, g_fog_readback, 0, kFogPoints * kFogPointBytes);
    cmd->barrier(g_debug_buffer, resource_usage::copy_source, resource_usage::unordered_access);
    queue->flush_immediate_command_list();
    copied_at = frame;
    copied_buffer = g_fog_readback.handle;
    pending = true;
}

void update_light_steps(uint64_t frame)
{
    static int steps[glow_map::kClasses] = {0, 0, 0};
    static bool night = true, told = false;
    static float vis_held = -1.0f;
    static uint64_t last = 0;
    constexpr float kMile = 1609.344f;
    float target[glow_map::kClasses];
    // (the classes' factors, a step's factor and the day's boost: developers' settings; a release's go by the defaults)
    for (int c = 0; c < glow_map::kClasses; ++c)
        target[c] = g_developer ? g_light_levels[c].load(std::memory_order_relaxed) : 1.0f;
    const int mode = g_light_mode.load(std::memory_order_relaxed);
    if (mode > 0)
    {
        const float sun = weather::sun_elevation_deg(), haze_km = weather::haze_visibility_km();
        // (the extinction followed over kLightVisSeconds: in patchy mist the fog at the camera goes up and down
        // within seconds. 17 Dec, EDDK at night, 2 to 10 km: the runway's step went 1, 2, 3 and back every half
        // minute, each change a fade and three or four glow maps: the glow jumped)
        static float sigma = -1.0f;
        static int mode_was = -1;
        static auto then = std::chrono::steady_clock::now();
        const auto clock = std::chrono::steady_clock::now();
        const float dt = std::chrono::duration<float>(clock - then).count();
        then = clock;
        const float sigma_now = (std::isfinite(haze_km) && haze_km > 0.0f ? 3.0f / (haze_km * 1000.0f) : 0.0f) +
                                std::max(g_fog_sigma_read.load(std::memory_order_relaxed), 0.0f);
        const bool fresh = sigma < 0.0f || mode != mode_was || dt > 5.0f;
        sigma = fresh ? sigma_now : sigma + (sigma_now - sigma) * (1.0f - std::exp(-std::max(dt, 0.0f) / kLightVisSeconds));
        const float vis = sigma > 0.0f ? 3.0f / sigma : 1e6f;
        // (sunset and sunrise with a degree between: no flapping)
        if (std::isfinite(sun))
            night = night ? sun < 0.5f : sun < -0.5f;
        if (vis_held < 0.0f || vis > vis_held * 1.1f || vis < vis_held / 1.1f)
            vis_held = vis;
        const float miles = vis_held / kMile;
        int now[glow_map::kClasses];
        now[glow_map::kClassRunway] = night ? (miles < 1.0f ? 4 : miles < 3.0f ? 3 : miles <= 5.0f ? 2 : 1)
                                            : (miles < 1.0f ? 5 : miles < 2.0f ? 4 : 3);
        now[glow_map::kClassTaxiway] = night ? (miles < 1.0f ? 4 : 3) : (miles < 1.0f ? 5 : 3);
        now[glow_map::kClassPapi] = night ? 3 : 4;
        if (mode > 1)
            now[glow_map::kClassRunway] = now[glow_map::kClassTaxiway] = now[glow_map::kClassPapi] = mode - 1;
        // (each class by itself; the app's choice, a held step and the first one at once)
        static std::chrono::steady_clock::time_point up_since[glow_map::kClasses], down_since[glow_map::kClasses];
        static int down_most[glow_map::kClasses] = {0, 0, 0};
        const bool at_once = !told || fresh || mode > 1;
        mode_was = mode;
        for (int c = 0; c < glow_map::kClasses; ++c)
        {
            const auto since = [&](std::chrono::steady_clock::time_point t) { return std::chrono::duration<float>(clock - t).count(); };
            if (at_once || now[c] == steps[c])
            {
                up_since[c] = down_since[c] = clock;
                down_most[c] = 0;
            }
            else if (now[c] > steps[c])
            {
                down_since[c] = clock;
                down_most[c] = 0;
                if (since(up_since[c]) < kLightStepUpSeconds)
                    now[c] = steps[c];
                else
                    up_since[c] = clock;
            }
            else
            {
                up_since[c] = clock;
                down_most[c] = std::max(down_most[c], now[c]);
                if (since(down_since[c]) < kLightStepDownSeconds)
                    now[c] = steps[c];
                else
                {
                    now[c] = down_most[c];
                    down_since[c] = clock;
                    down_most[c] = 0;
                }
            }
        }
        if (!told || std::memcmp(now, steps, sizeof now) != 0)
        {
            char line[200];
            snprintf(line, sizeof(line), "the lights' steps: runway %d, taxiway %d, PAPI %d (%s, visibility %.0f m: haze "
                     "%.1f km, fog %.4g /m)", now[glow_map::kClassRunway], now[glow_map::kClassTaxiway],
                     now[glow_map::kClassPapi], night ? "night" : "day", double(vis_held), double(haze_km),
                     double(g_fog_sigma_read.load(std::memory_order_relaxed)));
            event(reshade::log::level::info, line);
            std::memcpy(steps, now, sizeof now);
            told = true;
        }
        const float factor = g_developer ? g_light_step_factor.load(std::memory_order_relaxed) : 2.236f;
        const float ref = g_developer ? g_light_step_ref.load(std::memory_order_relaxed) : 3.0f;
        // (the day's share: 0 with the sun under the horizon, 1 from kLightDayFull up. 17 Dec, capture 1660: coming
        // in from 6 degrees under it, dusk in fog had the lights at 8.8, the aureoles flat white discs; captures
        // 1665 / 1669: full only at 6 degrees up, the picture was a day's with the share still a quarter)
        // in quarters, each held for half a degree past its limit: every change of a level is an upload and a new
        // glow map (17 Dec: followed smoothly, 79 maps in five minutes of dusk)
        static float day = 0.0f;
        if (std::isfinite(sun))
        {
            const float share = std::clamp(sun / kLightDayFull, 0.0f, 1.0f);
            const float quarter = std::round(share * 4.0f) / 4.0f;
            if (quarter != day && (std::fabs(share - day) > 0.125f + 0.1f / kLightDayFull || share == 0.0f || share == 1.0f))
            {
                day = quarter;
                char line[120];
                snprintf(line, sizeof(line), "the lights' steps: the day's share %.2f (the sun %.2f deg up)", double(day),
                         double(sun));
                event(reshade::log::level::info, line);
            }
        }
        const float boost = std::pow(g_developer ? g_light_day_boost.load(std::memory_order_relaxed) : 5.0f, day);
        for (int c = 0; c < glow_map::kClasses; ++c)
        {
            const float up = float(steps[c]) - ref;
            const float level = boost * std::pow(up < 0.0f ? kLightStepDown : factor, up);
            target[c] *= day > 0.0f ? std::min(level, kLightDayMax) : level;
        }
    }
    else
        told = false;
    // (towards the target by at most 3 % every 4 presents: a factor of 2 in about 1.5 s at 60 presents a second)
    if (frame - last < 4)
        return;
    last = frame;
    for (int c = 0; c < glow_map::kClasses; ++c)
    {
        const float t = std::clamp(target[c], 0.01f, 100.0f), was = g_light_now[c].load(std::memory_order_relaxed);
        const float next = t > was ? std::min(was * 1.03f, t) : std::max(was / 1.03f, t);
        g_light_now[c].store(next, std::memory_order_relaxed);
    }
}

// The lights' aureoles' settings to the debug buffer (kLightAureole): when they change, and every few seconds anew
// (16 bytes; a new buffer starts without them). With them the lights'
// levels (kLightLevel, the next floats, a class each: the app's Airport light brightness, in every build).
void upload_aureole_settings(effect_runtime *runtime, uint64_t frame)
{
    static float sent[4 + glow_map::kClasses] = {-1.0f};
    static uint64_t sent_buffer = 0, sent_frame = 0;
    if (g_debug_buffer.handle == 0 || g_aureole_upload.handle == 0)
        return;
    const float degrees = 3.14159265f / 180.0f;
    // (C50 = 1: the fog's forward share of the sprite's own flux, nothing added. A gain of 200 at first, a guess
    // that the sim's cores are dim: white blobs; the user's 0.005 with it was this 1)
    constexpr float kAureoleGain = 1.0f;
    static_assert(kLightLevel == kLightAureole + 4 * sizeof(float) && glow_map::kClasses == 3);
    float now[4 + glow_map::kClasses] = {g_light_fog.load(std::memory_order_relaxed)
                                             ? g_aureole_strength.load(std::memory_order_relaxed) * kAureoleGain : 0.0f,
                                         g_aureole_width.load(std::memory_order_relaxed) * degrees,
                                         std::tan(g_aureole_reach.load(std::memory_order_relaxed) * degrees), 0.5f};
    for (int c = 0; c < glow_map::kClasses; ++c)
        now[4 + c] = g_light_now[c].load(std::memory_order_relaxed);
    const bool changed = std::memcmp(now, sent, sizeof(now)) != 0 || sent_buffer != g_debug_buffer.handle;
    if (!changed && frame - sent_frame < 300)
        return;
    device *dev = runtime->get_device();
    void *mapped = nullptr;
    if (!dev->map_buffer_region(g_aureole_upload, 0, sizeof(now), map_access::write_only, &mapped) || mapped == nullptr)
        return;
    std::memcpy(mapped, now, sizeof(now));
    dev->unmap_buffer_region(g_aureole_upload);
    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_dest);
    cmd->copy_buffer_region(g_aureole_upload, 0, g_debug_buffer, kLightAureole, sizeof(now));
    cmd->barrier(g_debug_buffer, resource_usage::copy_dest, resource_usage::unordered_access);
    queue->flush_immediate_command_list();
    // (the log's line: developers'; a release's log has the steps' own line, not every stage of a fade)
    if (g_developer && changed && (now[0] > 0.0f || sent[0] > 0.0f || std::memcmp(now + 4, sent + 4, sizeof(float) * glow_map::kClasses) != 0))
    {
        char line[240];
        snprintf(line, sizeof(line), "aureoles: strength %g, width %g deg, reach %g deg; the lights' levels: runway %g, "
                 "taxiway %g, PAPI %g", double(now[0] / kAureoleGain),
                 double(g_aureole_width.load(std::memory_order_relaxed)), double(g_aureole_reach.load(std::memory_order_relaxed)),
                 double(now[4 + glow_map::kClassRunway]), double(now[4 + glow_map::kClassTaxiway]),
                 double(now[4 + glow_map::kClassPapi]));
        event(reshade::log::level::info, line);
    }
    std::memcpy(sent, now, sizeof(now));
    sent_buffer = g_debug_buffer.handle;
    sent_frame = frame;
}

// The METAR anchoring's station table into the debug buffer, when it changed
// (fades and crossfades change it every frame while they run), at most every
// kAnchorUploadFrames frames.
void upload_anchor_table(effect_runtime *runtime, uint64_t frame)
{
    if (g_anchor_upload.handle == 0 || g_debug_buffer.handle == 0)
        return;
    std::array<uint8_t, weather::kAnchorTableBytes> table;
    weather::cloud_anchor_table(table);
    if (g_anchor_uploads != 0 && (table == g_anchor_uploaded || frame - g_anchor_uploaded_at < kAnchorUploadFrames))
        return;
    device *dev = runtime->get_device();
    const uint64_t offset = uint64_t(weather::kAnchorTableBytes) * (g_anchor_uploads % kAnchorUploadSlots);
    void *mapped = nullptr;
    if (!dev->map_buffer_region(g_anchor_upload, offset, weather::kAnchorTableBytes, map_access::write_only, &mapped) ||
        mapped == nullptr)
        return;
    std::memcpy(mapped, table.data(), table.size());
    dev->unmap_buffer_region(g_anchor_upload);
    command_queue *queue = runtime->get_command_queue();
    command_list *cmd = queue->get_immediate_command_list();
    cmd->barrier(g_debug_buffer, resource_usage::unordered_access, resource_usage::copy_dest);
    cmd->copy_buffer_region(g_anchor_upload, offset, g_debug_buffer, kCloudGenRegion + kCloudGenAnchor,
                            weather::kAnchorTableBytes);
    cmd->barrier(g_debug_buffer, resource_usage::copy_dest, resource_usage::unordered_access);
    queue->flush_immediate_command_list();
    g_anchor_uploaded = table;
    g_anchor_uploaded_at = frame;
    ++g_anchor_uploads;
    uint32_t haze_word;
    std::memcpy(&haze_word, table.data() + 12, 4);
    g_haze_rows.store(haze_word == anchor::kHazeMagic, std::memory_order_relaxed);
}

// The next capture's number (captures and GPU times count together).
uint32_t next_capture_id()
{
    if (g_capture_id == 0)
    {
        // continue after the captures already on disk, so a new session doesn't overwrite them
        std::error_code ec;
        for (const auto &f : fs::directory_iterator(g_data_dir / "logs" / "captures", ec))
        {
            const std::string name = f.path().filename().string();
            if (name.ends_with("_sky_atmosphere.txt") || name.ends_with("_draws.tsv") || name.ends_with("_ab.tsv"))
                g_capture_id = std::max(g_capture_id, uint32_t(std::strtoul(name.c_str(), nullptr, 10)));
        }
        for (const auto &f : fs::directory_iterator(g_data_dir / "logs" / "recordings", ec))  // (recorder.h)
            if (f.is_directory())
                g_capture_id = std::max(g_capture_id,
                                        uint32_t(std::strtoul(f.path().filename().string().c_str(), nullptr, 10)));
    }
    return ++g_capture_id;
}

// The A/B test's progress (ab_test.h), on the present thread.
struct AbRun
{
    enum class Phase
    {
        idle,
        scouting,  // which of the mod's compute pipelines does the game bind?
        running,   // the sides take turns
        reading,   // waiting for the GPU to have run the last frames
    } phase = Phase::idle;
    ab::Request request;
    uint32_t id = 0;
    uint64_t until = 0;  // scouting: its end; running: the time-out; reading: when to read
    std::string pipelines;  // "entry 0x<crc>, ..." in the test
} g_ab_run;

std::string ab_side_name(const std::string &set)
{
    return set.empty() ? "the loaded shaders" : set;
}

// Tones for whoever holds the view (Beep blocks, so on a thread of its own): measuring begins (one), the result is
// in (two, rising), the test failed (one, low).
enum class AbTone
{
    start,
    done,
    failed,
};
void ab_beep(AbTone tone)
{
    std::thread([tone] {
        switch (tone)
        {
        case AbTone::start:
            Beep(660, 180);
            break;
        case AbTone::done:
            Beep(660, 140);
            Beep(990, 220);
            break;
        case AbTone::failed:
            Beep(300, 450);
            break;
        }
    }).detach();
}

// The test's end: its line to events.log and to <DataPath>/ab/result.txt (tools/ab.py waits for it).
void finish_ab(const std::string &line, bool ok)
{
    event(ok ? reshade::log::level::info : reshade::log::level::warning,
          "A/B " + std::to_string(g_ab_run.id) + ": " + line);
    std::ofstream(g_data_dir / "ab" / "result.txt") << g_ab_run.id << '\n' << line << '\n';
    g_ab_run.phase = AbRun::Phase::idle;
    ab_beep(ok ? AbTone::done : AbTone::failed);
}

// The .cso files of <DataPath>/ab/<set>, by crc.
std::unordered_map<uint32_t, std::vector<uint8_t>> load_ab_set(const std::string &set)
{
    std::unordered_map<uint32_t, std::vector<uint8_t>> result;
    std::error_code ec;
    for (const auto &item : fs::directory_iterator(g_data_dir / "ab" / set, ec))
    {
        if (item.path().extension() != ".cso")
            continue;
        try
        {
            const auto crc = static_cast<uint32_t>(std::stoul(item.path().stem().string(), nullptr, 16));
            if (std::vector<uint8_t> code = read_file(item.path()); !code.empty())
                result[crc] = std::move(code);
        }
        catch (const std::exception &)
        {
        }
    }
    return result;
}

// After scouting: the sets' pipelines for the mod's compute pipelines the game bound whose shader B has, and the
// test on.
void start_ab(uint64_t frame)
{
    const ab::Request &request = g_ab_run.request;
    const auto b = load_ab_set(request.b);
    const auto a = request.a.empty() ? std::unordered_map<uint32_t, std::vector<uint8_t>>{} : load_ab_set(request.a);
    if (b.empty() || (!request.a.empty() && a.empty()))
        return finish_ab("no shaders in " + (g_data_dir / "ab" / (b.empty() ? request.b : request.a)).string(), false);
    struct Job
    {
        uint64_t handle;
        uint32_t crc;
        pipeline_layout layout;
        device *dev;
        std::string entry;
    };
    std::vector<Job> jobs;
    {
        const std::shared_lock lock(g_mutex);
        const std::lock_guard ab_lock(g_ab_mutex);
        for (const uint64_t handle : g_ab_bound)
            if (const auto it = g_pipelines.find(handle); it != g_pipelines.end())
            {
                const TrackedPipeline &info = it->second;
                if (!info.graphics && info.replacement.handle != 0 && info.dev != nullptr && b.contains(info.crc) &&
                    (a.empty() || a.contains(info.crc)) && g_layouts.contains(info.layout.handle))
                    jobs.push_back({handle, info.crc, info.layout, info.dev, info.entry});
            }
    }
    if (jobs.empty())
        return finish_ab("none of the mod's pipelines the game ran has a shader in ab/" + request.b +
                         " (clouds in view? the mod on?)", false);
    g_ab_run.pipelines.clear();
    for (const Job &job : jobs)
    {
        const pipeline pa = a.empty() ? pipeline{} : create_replacement(job.dev, job.layout, a.at(job.crc), job.crc);
        const pipeline pb = create_replacement(job.dev, job.layout, b.at(job.crc), job.crc);
        const std::unique_lock lock(g_mutex);
        const auto it = g_pipelines.find(job.handle);
        if (it == g_pipelines.end() || pb.handle == 0 || (!a.empty() && pa.handle == 0))
        {
            retire(job.dev, pa);
            retire(job.dev, pb);
            continue;
        }
        it->second.ab = {pa, pb};
        g_ab_run.pipelines += (g_ab_run.pipelines.empty() ? "" : ", ") + job.entry + ' ' + hex32(job.crc);
    }
    if (g_ab_run.pipelines.empty())
        return finish_ab("the sets' pipelines couldn't be created", false);
    // no stale times: the readback zeroed (a list that never ran leaves its slots 0)
    void *mapped = nullptr;
    if (g_debug_device != nullptr &&
        g_debug_device->map_buffer_region(g_ab_readback, 0, uint64_t(kAbTimers) * 8, map_access::write_only, &mapped) &&
        mapped)
    {
        std::memset(mapped, 0, size_t(kAbTimers) * 8);
        g_debug_device->unmap_buffer_region(g_ab_readback);
    }
    {
        const std::lock_guard lock(g_ab_mutex);
        g_ab_stamps.clear();
        g_ab_in_frame.clear();
        g_ab_frame = 0;
        g_ab_seed = GetTickCount64() ^ (uint64_t(g_ab_run.id) << 32);
        g_ab_side = ab::side_of(0, g_ab_seed);
    }
    g_ab_next = 0;
    // (with frame generation two presents a frame; then some to spare)
    g_ab_run.until = frame + 3 * (kAbWarmupFrames + request.frames) + 600;
    g_ab_run.phase = AbRun::Phase::running;
    g_ab_serial = request.serial;
    g_ab_on = true;
    ab_beep(AbTone::start);
    event(reshade::log::level::info, "A/B " + std::to_string(g_ab_run.id) + ": " + ab_side_name(request.a) +
          " vs " + request.b + ", " + std::to_string(request.frames) + " frames, taking turns" +
              (request.serial ? " (each dispatch between UAV barriers)" : "") + ": " + g_ab_run.pipelines);
}

// The times read back: the result, every timed dispatch to captures/<id>_ab.tsv, and the sets' pipelines retired.
void read_ab()
{
    std::vector<AbStamp> stamps;
    {
        const std::lock_guard lock(g_ab_mutex);
        stamps.swap(g_ab_stamps);
    }
    const uint32_t used = std::min(g_ab_next.load(), kAbTimers);
    const uint64_t frequency = g_timer_frequency.load();
    std::vector<uint64_t> ticks;
    void *mapped = nullptr;
    if (used > 0 && g_debug_device != nullptr &&
        g_debug_device->map_buffer_region(g_ab_readback, 0, uint64_t(used) * 8, map_access::read_only, &mapped) &&
        mapped)
    {
        ticks.assign(static_cast<const uint64_t *>(mapped), static_cast<const uint64_t *>(mapped) + used);
        g_debug_device->unmap_buffer_region(g_ab_readback);
    }
    std::vector<ab::Sample> samples;
    const fs::path dir = g_data_dir / "logs" / "captures";
    std::error_code ec;
    fs::create_directories(dir, ec);
    std::ofstream file(dir / (std::to_string(g_ab_run.id) + "_ab.tsv"));
    file << "frame\tside\tcrc32\tgroups\tin front\tgpu us\n";
    size_t untimed = 0;
    std::unordered_set<uint64_t> background;  // frames with the sim's window behind another
    for (const AbStamp &s : stamps)
    {
        if (s.background)
            background.insert(s.frame);
        double us = -1.0;
        if (frequency > 0 && s.timer + 1 < ticks.size())
        {
            const uint64_t t0 = ticks[s.timer], t1 = ticks[s.timer + 1];
            if (t0 != 0 && t1 >= t0 && t1 - t0 < frequency)  // (under a second: else not run)
                us = double(t1 - t0) * 1e6 / double(frequency);
        }
        char line[160];
        snprintf(line, sizeof(line), "%" PRIu64 "\t%c\t%s\t%u x %u x %u\t%s\t", s.frame, s.side == 0 ? 'A' : 'B',
                 hex32(s.crc).c_str(), s.x, s.y, s.z, s.background ? "no" : "yes");
        file << line;
        if (us < 0.0)
        {
            file << "-\n";
            ++untimed;
            continue;
        }
        snprintf(line, sizeof(line), "%.1f\n", us);
        file << line;
        if (!s.background)
            samples.push_back({s.frame, s.side, us});
    }
    {
        const std::unique_lock lock(g_mutex);
        for (auto &[handle, info] : g_pipelines)
            if (info.ab[0].handle != 0 || info.ab[1].handle != 0)
            {
                retire(info.dev, info.ab[0]);
                retire(info.dev, info.ab[1]);
                info.ab = {};
            }
    }
    const ab::Summary summary = ab::summarize(samples, kAbWarmupFrames);
    std::string line = ab::describe(summary, ab_side_name(g_ab_run.request.a), g_ab_run.request.b) + "; " +
                       g_ab_run.pipelines;
    if (untimed > 0)
        line += "; " + std::to_string(untimed) + " dispatch(es) without a time";
    if (!background.empty())
        line += "; " + std::to_string(background.size()) +
                " frame(s) left out: the sim's window wasn't in front (keep it in front while a test runs)";
    finish_ab(line, summary.valid());
}

// Once per present on a developer's install: the A/B test's request (<DataPath>/ab/request.txt), and the test.
// window: the sim's, to see whether it's in front.
void advance_ab(uint64_t frame, void *window)
{
    if (g_ab_run.phase != AbRun::Phase::idle)
    {
        const HWND front = GetForegroundWindow();
        g_ab_foreground.store(front != nullptr && window != nullptr &&
                                  GetAncestor(front, GA_ROOT) == GetAncestor(static_cast<HWND>(window), GA_ROOT),
                              std::memory_order_relaxed);
    }
    switch (g_ab_run.phase)
    {
    case AbRun::Phase::idle:
    {
        const fs::path file = g_data_dir / "ab" / "request.txt";
        std::error_code ec;
        if (frame % kAbPollFrames != 0 || !fs::exists(file, ec))
            return;
        std::string text;
        {
            std::ifstream in(file);
            text.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
        }
        fs::remove(file, ec);
        g_ab_run = {};
        g_ab_run.id = next_capture_id();
        g_ab_run.request = ab::parse_request(text);
        if (!g_ab_run.request.error.empty())
            return finish_ab("request.txt: " + g_ab_run.request.error, false);
        if (g_ab_heap == nullptr)
            return finish_ab("no GPU timestamps (see the start of this log)", false);
        if (!g_enabled.load())
            return finish_ab("the mod is off (its toggle hotkey): nothing to compare", false);
        {
            const std::lock_guard lock(g_ab_mutex);
            g_ab_bound.clear();
        }
        g_ab_scouting = true;
        g_ab_run.until = frame + kAbScoutFrames;
        g_ab_run.phase = AbRun::Phase::scouting;
        return;
    }
    case AbRun::Phase::scouting:
        if (frame < g_ab_run.until)
            return;
        g_ab_scouting = false;
        start_ab(frame);
        return;
    case AbRun::Phase::running:
    {
        uint64_t done;
        {
            const std::lock_guard lock(g_ab_mutex);
            done = g_ab_frame;
        }
        if (done < kAbWarmupFrames + g_ab_run.request.frames && frame < g_ab_run.until &&
            g_ab_next.load() + 64 < kAbTimers)
            return;
        g_ab_on = false;
        g_ab_run.until = frame + kGpuTimerDelayFrames;
        g_ab_run.phase = AbRun::Phase::reading;
        return;
    }
    case AbRun::Phase::reading:
        if (frame >= g_ab_run.until)
            read_ab();
        return;
    }
}

// Ctrl+Shift+F12: the draw log alone, for its GPU times. No capture is armed, so no
// replacement writes its capture data in the frames timed; with F9 off they're stock.
void request_gpu_times(uint64_t frame)
{
    if (g_timer_heap == nullptr)
    {
        event(reshade::log::level::warning, "GPU times unavailable: no timestamps (see the start of this log)");
        return;
    }
    if (const uint64_t first = g_draw_log_frame.load();
        first != UINT64_MAX && frame < first + kDrawLogFrames + kGpuTimerDelayFrames)
        return;  // (one draw log at a time)
    {
        const std::lock_guard lock(g_draw_log_mutex);
        g_draw_log.clear();
    }
    g_draw_log_id = next_capture_id();
    g_timer_next = 0;
    g_draw_log_frame = frame + 1;
    event(reshade::log::level::info, "GPU times " + std::to_string(g_draw_log_id) + ": the next frames, " +
          (g_enabled ? "the mod's" : "stock (replacements are OFF)"));
}

void request_capture(uint64_t frame)
{
    if (g_debug_buffer.handle == 0)
    {
        event(reshade::log::level::warning, "capture unavailable: debug resources were not created");
        return;
    }
    if (g_capture.load() != Capture::idle)
        return;
    next_capture_id();
    g_capture_stamp = g_capture_id;
    g_capture_dispatches = 0;
    g_capture_radar_draws = 0;
    g_capture_wants_radar = g_capture_radar_due.exchange(false);
    g_capture_armed_at = frame;
    g_capture_copy_pending = false;
    {
        const std::lock_guard lock(g_seen_mutex);
        g_capture_order.clear();
    }
    {
        const std::lock_guard lock(g_draw_log_mutex);
        g_draw_log.clear();
    }
    g_draw_log_id = g_capture_id;
    g_timer_next = 0;
    g_draw_log_frame = frame + 1;  // the next whole frames (kDrawLogFrames)
    g_capture = Capture::armed;
    event(reshade::log::level::info, "capture " + std::to_string(g_capture_id) + " armed" +
          (g_enabled ? "" : " (replacements are OFF; it completes once they're back on)"));
}

void log_dispatch_rates(uint64_t frame)
{
    std::unordered_map<std::string, uint64_t> counts;
    {
        const std::lock_guard lock(g_seen_mutex);
        counts.swap(g_dispatch_counts);
    }
    std::string line = "frames " + std::to_string(frame - kDispatchRateFrames) + "-" + std::to_string(frame) + ':';
    for (const auto &[entry, count] : counts)
    {
        char buf[160];
        snprintf(buf, sizeof(buf), " %s %.2f/frame;", entry.c_str(), double(count) / kDispatchRateFrames);
        line += buf;
    }
    write_line(g_rate_log, line);
}

// ---------------------------------------------------------------- events

// The cloud tunables' ring, mapped for as long as it exists. Without it the
// mod's compute shaders stay stock (on_bind_pipeline).
void create_cloud_settings(device *dev)
{
    if (g_cloud_settings.handle != 0)
        return;
    if (!dev->create_resource(resource_desc(kCloudSettingsBytes, memory_heap::upload, resource_usage::constant_buffer),
                              nullptr, resource_usage::cpu_access, &g_cloud_settings))
    {
        event(reshade::log::level::error, "failed to create the cloud tunables' buffer; the mod's compute shaders stay off");
        return;
    }
    void *mapped = nullptr;
    if (!dev->map_buffer_region(g_cloud_settings, 0, kCloudSettingsBytes, map_access::write_only, &mapped) ||
        mapped == nullptr)
    {
        dev->destroy_resource(std::exchange(g_cloud_settings, resource{}));
        event(reshade::log::level::error, "failed to map the cloud tunables' buffer; the mod's compute shaders stay off");
        return;
    }
    std::memset(mapped, 0, kCloudSettingsBytes);
    g_cloud_settings_device = dev;
    g_cloud_settings_mapped = static_cast<uint8_t *>(mapped);
    g_cloud_settings_base = reinterpret_cast<ID3D12Resource *>(g_cloud_settings.handle)->GetGPUVirtualAddress();
    g_cloud_settings_writes = 0;
    check_device(dev, "creating the cloud tunables' buffer");
    event(reshade::log::level::info, "cloud tunables' buffer created: " + std::to_string(kCloudSettingsSlots) +
          " slots of " + std::to_string(kCloudSettingsSlotBytes) + " bytes");
}

void destroy_cloud_settings(device *dev)
{
    g_cloud_settings_va.store(0, std::memory_order_release);
    g_cloud_settings_mapped = nullptr;
    g_cloud_settings_device = nullptr;
    if (g_cloud_settings.handle != 0)
    {
        dev->unmap_buffer_region(g_cloud_settings);
        dev->destroy_resource(std::exchange(g_cloud_settings, resource{}));
    }
}

// Once per frame, after update_effective_tunables: the cloud tunables into the
// ring's next slot if they changed. Command lists recorded from then on get
// that slot (before_dispatch); earlier ones keep theirs.
void write_cloud_settings()
{
    if (g_cloud_settings_mapped == nullptr)
        return;
    std::array<float, kCloudTunableCount> cloud;
    {
        const std::shared_lock lock(g_mutex);
        cloud = g_effective_cloud_tunables;
    }
    const float beam = g_lamp_beam.load(std::memory_order_relaxed);
    const float glow = g_lamp_glow.load(std::memory_order_relaxed);
    const float tex = g_lamp_tex.load(std::memory_order_relaxed);
    const float ambient = g_cloud_ambient.load(std::memory_order_relaxed);
    const float edge = g_solid_edge.load(std::memory_order_relaxed);
    if (g_cloud_settings_writes != 0 && std::memcmp(cloud.data(), g_cloud_settings_written.data(), sizeof(cloud)) == 0 &&
        beam == g_cloud_settings_beam && glow == g_cloud_settings_glow && tex == g_cloud_settings_tex &&
        ambient == g_cloud_settings_ambient && edge == g_cloud_settings_edge)
        return;
    const uint64_t offset = (g_cloud_settings_writes % kCloudSettingsSlots) * kCloudSettingsSlotBytes;
    std::array<uint8_t, kCloudSettingsSlotBytes> slot = {};  // (the spare values 0)
    std::memcpy(slot.data(), cloud.data(), sizeof(cloud));
    // ... and the cloud constants from them, after C0..C35
    std::array<float, cloud_constants::kCount> constants;
    cloud_constants::compute(cloud.data(), constants.data());
    std::memcpy(slot.data() + sizeof(cloud), constants.data(), sizeof(constants));
    const float beam_n = beam * beam;  // (the lamps' beams: kLampBeamFloat, C41 squared)
    std::memcpy(slot.data() + 4 * kLampBeamFloat, &beam_n, sizeof(beam_n));
    std::memcpy(slot.data() + 4 * kLampGlowFloat, &glow, sizeof(glow));  // (their glow's strength, C42)
    std::memcpy(slot.data() + 4 * kLampTexFloat, &tex, sizeof(tex));     // (the wisps' strength, C44)
    const float ambient_off = 1.0f - ambient;  // (the clouds' sky light, C43: 0 = stock)
    std::memcpy(slot.data() + 4 * kCloudAmbientFloat, &ambient_off, sizeof(ambient_off));
    std::memcpy(slot.data() + 4 * kSolidEdgeFloat, &edge, sizeof(edge));  // (solid edges, C45)
    std::memcpy(g_cloud_settings_mapped + offset, slot.data(), slot.size());  // (write-combined memory: written once)
    g_cloud_settings_written = cloud;
    g_cloud_settings_beam = beam;
    g_cloud_settings_glow = glow;
    g_cloud_settings_tex = tex;
    g_cloud_settings_ambient = ambient;
    g_cloud_settings_edge = edge;
    ++g_cloud_settings_writes;
    g_cloud_settings_va.store(g_cloud_settings_base + offset, std::memory_order_release);
}

// Created on the first present rather than at device creation, so nothing of
// ours touches the device while the game is still initialising it. Each step
// is logged separately; a failure only disables captures.
void create_debug_resources(device *dev)
{
    if (dev->get_api() != device_api::d3d12)
        return;
    create_cloud_settings(dev);  // (on its own: a failure here turns off the compute replacements, not captures)
    const resource_desc buffer_desc(kDebugBufferSize, memory_heap::default_,
                                    resource_usage::unordered_access | resource_usage::copy_source |
                                        resource_usage::copy_dest);
    const resource_desc readback_desc(kDebugBufferSize, memory_heap::readback, resource_usage::copy_dest);

    const char *failed = nullptr;
    if (!dev->create_resource(buffer_desc, nullptr, resource_usage::unordered_access, &g_debug_buffer))
        failed = "debug buffer";
    // ReShade 6.8's D3D12 backend uses the view "size" as NumElements, not bytes
    // (the header says bytes). Passing bytes made the view overrun the buffer,
    // and D3D12 removed the device for it.
    else if (!dev->create_resource_view(g_debug_buffer, resource_usage::unordered_access,
                                        resource_view_desc(format::r32_uint, 0, kDebugBufferSize / 4), &g_debug_view))
        failed = "debug buffer view";
    else if (!dev->create_resource(readback_desc, nullptr, resource_usage::copy_dest, &g_readback))
        failed = "readback buffer";
    // the station table's upload ring: without it only the anchoring is off
    else if (!dev->create_resource(resource_desc(weather::kAnchorTableBytes * kAnchorUploadSlots, memory_heap::upload,
                                                 resource_usage::copy_source),
                                   nullptr, resource_usage::cpu_access, &g_anchor_upload))
        event(reshade::log::level::warning, "failed to create the station table's upload buffer; METAR anchoring off");
    // the airport glow map's buffers: without them only that is off
    if (failed == nullptr &&
        (!dev->create_resource(resource_desc(kGlowBytes, memory_heap::upload, resource_usage::copy_source), nullptr,
                               resource_usage::cpu_access, &g_glow_upload) ||
         !dev->create_resource(resource_desc(kGlowReadbackBytes, memory_heap::readback, resource_usage::copy_dest), nullptr,
                               resource_usage::copy_dest, &g_glow_readback)))
        event(reshade::log::level::warning, "failed to create the glow map's buffers; ground glow off");
    if (failed == nullptr && !dev->create_resource(resource_desc(256, memory_heap::upload, resource_usage::copy_source), nullptr,
                                                    resource_usage::cpu_access, &g_aureole_upload))
        event(reshade::log::level::warning, "failed to create the lights' settings buffer; the airport lights' "
                                            "brightness and the aureoles off");
    // (the fog record's readback, for the airport lights' steps: without it they go by the haze alone)
    if (failed == nullptr && !dev->create_resource(resource_desc(kFogPoints * kFogPointBytes, memory_heap::readback,
                                                                 resource_usage::copy_dest), nullptr,
                                                    resource_usage::copy_dest, &g_fog_readback))
        event(reshade::log::level::warning, "failed to create the fog record's readback; the airport lights' steps "
                                            "by the haze alone");
    check_device(dev, "creating debug resources");

    if (failed == nullptr)
    {
        g_debug_device = dev;
        // the draw log's GPU times: without them the log has none
        const D3D12_QUERY_HEAP_DESC timers = {D3D12_QUERY_HEAP_TYPE_TIMESTAMP, kGpuTimers, 0};
        if (!dev->create_resource(resource_desc(uint64_t(kGpuTimers) * 8, memory_heap::readback,
                                                resource_usage::copy_dest),
                                  nullptr, resource_usage::copy_dest, &g_timer_readback) ||
            FAILED(reinterpret_cast<ID3D12Device *>(dev->get_native())
                       ->CreateQueryHeap(&timers, IID_PPV_ARGS(&g_timer_heap))))
        {
            g_timer_heap = nullptr;
            event(reshade::log::level::warning, "failed to create the GPU timestamps; the draw log has no GPU times");
        }
        // the performance report's: without them it has the frame rate only
        const D3D12_QUERY_HEAP_DESC frame_timers = {D3D12_QUERY_HEAP_TYPE_TIMESTAMP, kFrameTimers, 0};
        if (!dev->create_resource(resource_desc(uint64_t(kFrameTimers) * 8, memory_heap::readback,
                                                resource_usage::copy_dest),
                                  nullptr, resource_usage::copy_dest, &g_frame_timer_readback) ||
            FAILED(reinterpret_cast<ID3D12Device *>(dev->get_native())
                       ->CreateQueryHeap(&frame_timers, IID_PPV_ARGS(&g_frame_timer_heap))))
        {
            g_frame_timer_heap = nullptr;
            event(reshade::log::level::warning,
                  "failed to create the performance report's GPU timestamps; it measures the frame rate only");
        }
        // the A/B test's (developer installs only)
        const D3D12_QUERY_HEAP_DESC ab_timers = {D3D12_QUERY_HEAP_TYPE_TIMESTAMP, kAbTimers, 0};
        if (g_developer &&
            (!dev->create_resource(resource_desc(uint64_t(kAbTimers) * 8, memory_heap::readback,
                                                 resource_usage::copy_dest),
                                   nullptr, resource_usage::copy_dest, &g_ab_readback) ||
             FAILED(reinterpret_cast<ID3D12Device *>(dev->get_native())
                        ->CreateQueryHeap(&ab_timers, IID_PPV_ARGS(&g_ab_heap)))))
        {
            g_ab_heap = nullptr;
            event(reshade::log::level::warning, "failed to create the A/B test's GPU timestamps; no A/B tests");
        }
        event(reshade::log::level::info, "debug resources created");
        return;
    }
    event(reshade::log::level::error, std::string("failed to create ") + failed + "; captures disabled");
    if (g_debug_view.handle != 0)
        dev->destroy_resource_view(std::exchange(g_debug_view, resource_view{}));
    if (g_debug_buffer.handle != 0)
        dev->destroy_resource(std::exchange(g_debug_buffer, resource{}));
}

// Only what belongs to the device being destroyed: other software in the sim's
// process may create and destroy a D3D12 device of its own (a 640 x 480 one
// at the start of a flight did, 2026-10-25), and tearing down the game's
// replacements and debug buffer then turned the mod off in that flight, and an
// F10 afterwards hung the GPU (the replacements' debug UAV was gone).
void on_destroy_device(device *dev)
{
    join_set_thread();  // (it may be making pipelines on this device)
    g_recorder.release(dev);
    std::vector<pipeline> pipes;
    {
        const std::unique_lock lock(g_mutex);
        const auto split = std::partition(g_graveyard.begin(), g_graveyard.end(),
                                          [dev](const Retired &r) { return r.dev != dev; });
        for (auto it = split; it != g_graveyard.end(); ++it)
            pipes.push_back(it->pipe);
        g_graveyard.erase(split, g_graveyard.end());
        for (auto it = g_pipelines.begin(); it != g_pipelines.end();)
        {
            if (it->second.dev != dev)
            {
                ++it;
                continue;
            }
            for (const pipeline p : {it->second.replacement, it->second.sets[1], it->second.sets[2], it->second.sets[3],
                                     it->second.ab[0], it->second.ab[1]})
                if (p.handle != 0)
                    pipes.push_back(p);
            it = g_pipelines.erase(it);  // (the game's pipeline goes with its device)
        }
    }
    for (const pipeline pipe : pipes)
        dev->destroy_pipeline(pipe);

    if (dev == g_cloud_settings_device)
        destroy_cloud_settings(dev);
    if (dev != g_debug_device)
    {
        if (!pipes.empty() || dev->get_api() == device_api::d3d12)
            event(reshade::log::level::info, "a D3D12 device other than the game's was destroyed: " +
                  std::to_string(pipes.size()) + " replacement(s) of its own released, the game's kept");
        return;
    }
    g_debug_device = nullptr;
    if (g_debug_view.handle != 0)
        dev->destroy_resource_view(std::exchange(g_debug_view, resource_view{}));
    if (g_debug_buffer.handle != 0)
        dev->destroy_resource(std::exchange(g_debug_buffer, resource{}));
    if (g_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_readback, resource{}));
    g_screen_grabber.release(dev);
    if (g_anchor_upload.handle != 0)
        dev->destroy_resource(std::exchange(g_anchor_upload, resource{}));
    g_glow_on.store(false, std::memory_order_relaxed);
    if (g_glow.job.valid())
        g_glow.job.wait();
    if (g_glow.mapped && g_glow_readback.handle != 0)
        dev->unmap_buffer_region(g_glow_readback);
    g_glow = GlowState{};
    if (g_glow_upload.handle != 0)
        dev->destroy_resource(std::exchange(g_glow_upload, resource{}));
    if (g_aureole_upload.handle != 0)
        dev->destroy_resource(std::exchange(g_aureole_upload, resource{}));
    if (g_glow_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_glow_readback, resource{}));
    if (g_fog_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_fog_readback, resource{}));
    if (g_timer_heap != nullptr)
        std::exchange(g_timer_heap, nullptr)->Release();
    if (g_timer_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_timer_readback, resource{}));
    g_frame_timing = false;
    if (g_frame_timer_heap != nullptr)
        std::exchange(g_frame_timer_heap, nullptr)->Release();
    if (g_frame_timer_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_frame_timer_readback, resource{}));
    g_ab_on = false;
    g_ab_scouting = false;
    if (g_ab_heap != nullptr)
        std::exchange(g_ab_heap, nullptr)->Release();
    if (g_ab_readback.handle != 0)
        dev->destroy_resource(std::exchange(g_ab_readback, resource{}));
}

void on_init_command_list(command_list *cmd_list)
{
    auto *state = cmd_list->create_private_data<CommandListState>();
    // (timestamps only where D3D12 allows them: not in bundles or copy lists)
    if (cmd_list->get_device()->get_api() == device_api::d3d12)
    {
        const D3D12_COMMAND_LIST_TYPE type = reinterpret_cast<ID3D12CommandList *>(cmd_list->get_native())->GetType();
        state->timeable = type == D3D12_COMMAND_LIST_TYPE_DIRECT || type == D3D12_COMMAND_LIST_TYPE_COMPUTE;
    }
}

void on_destroy_command_list(command_list *cmd_list)
{
    cmd_list->destroy_private_data<CommandListState>();
}

// The performance report's timestamp on a list now: its count (g_frame_timer_next).
uint64_t frame_timestamp(command_list *cmd_list)
{
    const uint64_t n = g_frame_timer_next.fetch_add(1, std::memory_order_relaxed);
    reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())
        ->EndQuery(g_frame_timer_heap, D3D12_QUERY_TYPE_TIMESTAMP, UINT(n % kFrameTimers));
    return n;
}

// ReShade calls reset_command_list before ID3D12GraphicsCommandList::Reset, while
// the list is still closed: a timestamp there would be lost. So the list's
// start is stamped at its first command (barrier, bind, clear, copy, draw,
// dispatch, ...), each of which calls this first.
void on_reset_command_list(command_list *cmd_list)
{
    if (auto *state = cmd_list->get_private_data<CommandListState>())
    {
        const bool timeable = state->timeable;
        *state = {};
        state->timeable = timeable;
        state->frame_pending = timeable && g_frame_timing.load(std::memory_order_relaxed) &&
                               g_frame_timer_heap != nullptr && cmd_list->get_device() == g_debug_device;
    }
}

void start_frame_timing(command_list *cmd_list)
{
    if (!g_frame_timing.load(std::memory_order_relaxed))
        return;
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || !state->frame_pending)
        return;
    state->frame_pending = false;
    if (g_frame_timer_heap != nullptr)
        state->frame_begin = frame_timestamp(cmd_list);
}

// The commands a list may start with that the add-on doesn't handle otherwise.
template <typename... Args>
void start_frame_timing_void(command_list *cmd_list, Args...)
{
    start_frame_timing(cmd_list);
}
template <typename... Args>
bool start_frame_timing_bool(command_list *cmd_list, Args...)
{
    start_frame_timing(cmd_list);
    return false;
}

// A list with draw log timestamps: one more at its end, then all of them resolved into
// the readback, contiguous runs at a time.
void on_close_command_list(command_list *cmd_list)
{
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state != nullptr && state->frame_begin != UINT64_MAX && g_frame_timer_heap != nullptr)
    {
        state->frame_end = frame_timestamp(cmd_list);
        auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
        const auto resolve = [&](uint64_t n) {
            native->ResolveQueryData(g_frame_timer_heap, D3D12_QUERY_TYPE_TIMESTAMP, UINT(n % kFrameTimers), 1,
                                     reinterpret_cast<ID3D12Resource *>(g_frame_timer_readback.handle),
                                     (n % kFrameTimers) * 8);
        };
        resolve(state->frame_begin);
        resolve(state->frame_end);
        for (const PassStamp &s : state->passes)
        {
            resolve(s.begin);
            resolve(s.end);
        }
    }
    if (state != nullptr && !state->ab_timers.empty() && g_ab_heap != nullptr)
    {
        auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
        for (const uint32_t timer : state->ab_timers)
            native->ResolveQueryData(g_ab_heap, D3D12_QUERY_TYPE_TIMESTAMP, timer, 2,
                                     reinterpret_cast<ID3D12Resource *>(g_ab_readback.handle), uint64_t(timer) * 8);
        state->ab_timers.clear();
    }
    if (state == nullptr || state->timers.empty() || g_timer_heap == nullptr)
        return;
    const std::string stamp = gpu_timestamp(cmd_list, *state);
    const uint64_t first = g_draw_log_frame.load(std::memory_order_relaxed);
    const uint64_t frame = g_frame.load(std::memory_order_relaxed);
    if (stamp != "-" && first != UINT64_MAX && frame < first + kDrawLogFrames + kGpuTimerDelayFrames)
    {
        const std::lock_guard lock(g_draw_log_mutex);
        if (g_draw_log.size() < kDrawLogMax)
            g_draw_log.push_back("close\t" + hex64(reinterpret_cast<uintptr_t>(cmd_list)) + "\t-\t-\t-\t-\t-\t" +
                                 stamp);
    }
    auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
    auto *readback = reinterpret_cast<ID3D12Resource *>(g_timer_readback.handle);
    std::vector<uint32_t> &timers = state->timers;
    std::sort(timers.begin(), timers.end());
    for (size_t i = 0; i < timers.size();)
    {
        size_t j = i + 1;
        while (j < timers.size() && timers[j] == timers[j - 1] + 1)
            ++j;
        native->ResolveQueryData(g_timer_heap, D3D12_QUERY_TYPE_TIMESTAMP, timers[i], UINT(j - i), readback,
                                 uint64_t(timers[i]) * 8);
        i = j;
    }
    timers.clear();
}

void on_init_pipeline_layout(device *dev, uint32_t count, const pipeline_layout_param *params, pipeline_layout layout)
{
    uint32_t mod_param = UINT32_MAX, cloud_param = UINT32_MAX, tlas_param = UINT32_MAX;
    for (uint32_t i = 0; i < count; ++i)
    {
        if (mod_param == UINT32_MAX && is_mod_param(params[i]))
            mod_param = i;
        if (cloud_param == UINT32_MAX && is_cloud_param(params[i]))
            cloud_param = i;
        if (tlas_param == UINT32_MAX && params[i].type == pipeline_layout_param_type::push_descriptors &&
            params[i].push_descriptors.type == descriptor_type::acceleration_structure &&
            params[i].push_descriptors.dx_register_space == g_mod_space)
            tlas_param = i;
    }
    auto copy = to_layout_params(count, params);
    // (injected: what ReShade made of our parameters, as the root signature has them)
    write_line(g_rootsig_log, "created " + hex64(layout.handle) + ", " + std::to_string(count) + " params" +
               (mod_param != UINT32_MAX ? " [injected, mod params at " + std::to_string(mod_param) +
                (cloud_param != UINT32_MAX ? ", cloud params at " + std::to_string(cloud_param) : "") + "]" +
                describe_params(copy, mod_param) : ""));
    if (mod_param != UINT32_MAX)
        check_device(dev, "creating the injected root signature");
    // The compute signature (the one with the TLAS) always gets the cloud tunables; without them as a root CBV,
    // compute replacements can't be given them, and stay stock (on_bind_pipeline).
    if (tlas_param != UINT32_MAX && cloud_param == UINT32_MAX)
        event(reshade::log::level::error, "the injected compute root signature " + hex64(layout.handle) +
              " has no root CBV for the cloud tunables; its replacements stay stock");

    const std::unique_lock lock(g_mutex);
    g_layouts[layout.handle] = std::move(copy);
    if (mod_param != UINT32_MAX)
        g_injected[layout.handle] = mod_param;
    if (cloud_param != UINT32_MAX)
        g_cloud_injected[layout.handle] = cloud_param;
    if (tlas_param != UINT32_MAX)
        g_tlas_injected[layout.handle] = tlas_param;
}

// Logged before creation: if the game stops right after one of these lines,
// that creation is what failed.
bool on_create_pipeline(device *, pipeline_layout layout, uint32_t count, const pipeline_subobject *subobjects)
{
    if (t_creating_replacement)
        return false;
    for (uint32_t i = 0; i < count; ++i)
    {
        if (subobjects[i].type != pipeline_subobject_type::compute_shader || subobjects[i].data == nullptr)
            continue;
        const auto &desc = *static_cast<const shader_desc *>(subobjects[i].data);
        if (desc.code != nullptr && desc.code_size != 0)
            write_line(g_create_log, hex32(crc32(desc.code, desc.code_size)) + '\t' + hex64(layout.handle));
    }
    return false;
}

void on_destroy_pipeline_layout(device *, pipeline_layout layout)
{
    const std::unique_lock lock(g_mutex);
    g_layouts.erase(layout.handle);
    g_injected.erase(layout.handle);
    g_cloud_injected.erase(layout.handle);
    g_tlas_injected.erase(layout.handle);
}

void on_init_pipeline(device *dev, pipeline_layout layout, uint32_t count, const pipeline_subobject *subobjects,
                      pipeline pipe)
{
    if (t_creating_replacement)
        return;

    uint32_t compute_crc = 0, pixel_crc = 0, pixel_index = UINT32_MAX, vertex_crc = 0, vertex_index = UINT32_MAX;
    bool is_compute = false;
    for (uint32_t i = 0; i < count; ++i)
    {
        const char *stage = stage_name(subobjects[i].type);
        if (stage == nullptr || subobjects[i].data == nullptr)
            continue;
        const auto &desc = *static_cast<const shader_desc *>(subobjects[i].data);
        if (desc.code == nullptr || desc.code_size == 0)
            continue;
        const uint32_t crc = crc32(desc.code, desc.code_size);
        log_shader(crc, stage, layout);
        if (subobjects[i].type == pipeline_subobject_type::compute_shader)
        {
            is_compute = true;
            compute_crc = crc;
        }
        else if (subobjects[i].type == pipeline_subobject_type::pixel_shader)
        {
            pixel_crc = crc;
            pixel_index = i;
        }
        else if (subobjects[i].type == pipeline_subobject_type::vertex_shader)
        {
            vertex_crc = crc;
            vertex_index = i;
        }
    }
    if (!is_compute && pixel_index != UINT32_MAX)
        record_graphics(pipe, pixel_crc, count, subobjects);
    if (is_compute)
    {
        const std::unique_lock lock(g_mutex);
        g_compute_shaders[pipe.handle] = compute_crc;
    }

    TrackedPipeline info;
    info.crc = is_compute ? compute_crc : pixel_crc;
    info.layout = layout;
    info.graphics = !is_compute;
    info.dev = dev;
    std::vector<uint8_t> code;
    // (developers: a replacement for the vertex shader, the light points' capture; only on an injected signature,
    // whose debug buffer it writes)
    std::vector<uint8_t> vertex_code;
    fs::path lazy_file;
    {
        const std::shared_lock lock(g_mutex);
        if (g_pipelines.contains(pipe.handle))  // init_pipeline repeats for the same handle
            return;
        if (info.graphics && vertex_index != UINT32_MAX && pixel_index != UINT32_MAX && g_injected.contains(layout.handle))
            if (const auto it = g_replacements.find(vertex_crc); it != g_replacements.end())
                vertex_code = it->second;
        if (const auto it = g_names.find(info.crc); it != g_names.end())
            info.entry = it->second;
        if (const auto it = g_injected.find(layout.handle); it != g_injected.end())
            info.mod_param = it->second;
        if (const auto it = g_cloud_injected.find(layout.handle); it != g_cloud_injected.end())
            info.cloud_param = it->second;
        if (const auto it = g_tlas_injected.find(layout.handle); it != g_tlas_injected.end())
            info.tlas_param = it->second;
        if (const auto it = g_replacements.find(info.crc); it != g_replacements.end())
            code = it->second;
        else if (const auto lazy = g_lazy_replacements.find(info.crc); lazy != g_lazy_replacements.end())
            lazy_file = lazy->second;
        info.set_files = info.graphics ? 0 : set_files_for(info.crc);
    }
    info.pass = info.graphics ? -1 : perf::pass_of(info.entry);
    info.watched = kWatchedEntries.contains(info.entry);
    info.radar = info.entry == "ph_rain_radar_horz";
    // The forward pass, particles and light points: replaced only where they
    // blend into the scene colour or the refraction buffer (their fog depends
    // on how), ph_base's replacement read from disk the first time a pipeline
    // needs it
    if (info.graphics && kForwardFogEntries.contains(info.entry))
    {
        info.fog_mode = info.mod_param != UINT32_MAX ? forward_fog_mode(count, subobjects) : 0;
        if (info.fog_mode == 0)
        {
            code.clear();
        }
        else if (code.empty() && !lazy_file.empty())
        {
            code = read_file(lazy_file);
            const std::unique_lock lock(g_mutex);
            g_replacements.try_emplace(info.crc, code);
        }
    }
    if (info.graphics && (pixel_index == UINT32_MAX || (code.empty() && vertex_code.empty() && !info.watched)))
        return;  // graphics pipelines are tracked only when replaced or watched

    if (info.watched || info.graphics)
        log_layout(info.crc, info.entry, layout);
    bool vertex_swapped = false;
    if (!code.empty() || !vertex_code.empty())
        info.replacement = info.graphics
            ? create_graphics_replacement(dev, layout, count, subobjects, pixel_index, code, info.crc, vertex_index,
                                          &vertex_code, &vertex_swapped)
            : create_replacement(dev, layout, code, compute_crc);
    if (info.replacement.handle != 0 && info.entry == "ch_deferred_shadows" && info.tlas_param != UINT32_MAX)
        info.lamp_shadows = make_lamp_shadows(dev, layout);
    if (info.replacement.handle != 0 && info.entry == "ch_volumetric_clouds_render" && info.mod_param != UINT32_MAX)
        info.glow_lattice = make_glow_lattice(dev, layout);
    if (info.graphics && info.replacement.handle == 0 && !info.watched)
        return;

    const pipeline replacement = info.replacement, tracer = info.lamp_shadows, lattice = info.glow_lattice;
    const std::string entry = info.entry;
    {
        const std::unique_lock lock(g_mutex);
        if (replacement.handle != 0)
            info.shader_index = shader_index_locked(info.crc);
        if (!g_pipelines.try_emplace(pipe.handle, std::move(info)).second)
        {
            retire(dev, replacement);  // another thread registered this pipeline first
            retire(dev, tracer);
            retire(dev, lattice);
            return;
        }
    }
    if (replacement.handle != 0)
        event(reshade::log::level::info, "replacing " + entry + ' ' + hex32(is_compute ? compute_crc : pixel_crc) +
              (is_compute ? "" : " (graphics pipeline " + hex64(pipe.handle) + ")") +
              (vertex_swapped ? ", with its vertex shader " + hex32(vertex_crc) : ""));
}

void on_destroy_pipeline(device *dev, pipeline pipe)
{
    pipeline replacement = {}, tracer = {}, lattice = {};
    std::array<pipeline, 4> sets = {};
    std::array<pipeline, 2> ab_pipes = {};
    {
        const std::unique_lock lock(g_mutex);
        g_graphics.erase(pipe.handle);
        const auto it = g_pipelines.find(pipe.handle);
        if (it == g_pipelines.end())
            return;
        replacement = it->second.replacement;
        sets = it->second.sets;
        ab_pipes = it->second.ab;
        tracer = it->second.lamp_shadows;
        lattice = it->second.glow_lattice;
        g_pipelines.erase(it);
    }
    // The game only destroys a pipeline once the GPU is done with it, and the
    // replacement (and the other cloud sets', an A/B test's, the shadow maps' tracer) was only ever used in its place.
    for (const pipeline p : {replacement, sets[1], sets[2], sets[3], ab_pipes[0], ab_pipes[1], tracer, lattice})
        if (p.handle != 0)
            dev->destroy_pipeline(p);
}

// An A/B test's side for a pipeline in it bound now, and the test's frame: a pipeline bound again begins the
// next frame, its side drawn with the others of its pair (ab::side_of).
int ab_side_now(pipeline pipe, uint64_t &frame)
{
    const std::lock_guard lock(g_ab_mutex);
    if (!g_ab_in_frame.insert(pipe.handle).second)
    {
        g_ab_in_frame = {pipe.handle};
        ++g_ab_frame;
        g_ab_side = ab::side_of(g_ab_frame, g_ab_seed);
    }
    frame = g_ab_frame;
    return g_ab_side;
}

// An A/B test's pipeline dispatched: timestamps right before and after it, so its time is its own. The add-on
// dispatches it here (on the native list: no events) and tells ReShade to skip the game's call.
bool ab_timed_dispatch(command_list *cmd_list, uint32_t x, uint32_t y, uint32_t z)
{
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || state->ab_side < 0 || g_ab_heap == nullptr || !state->timeable ||
        cmd_list->get_device() != g_debug_device)
        return false;
    const uint32_t timer = g_ab_next.fetch_add(2, std::memory_order_relaxed);
    if (timer + 2 > kAbTimers)
        return false;
    auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
    // (serial: the work before it done first, and its own before the second timestamp: ab::Request::serial)
    const bool serial = g_ab_serial.load(std::memory_order_relaxed);
    D3D12_RESOURCE_BARRIER all_uavs = {};
    all_uavs.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
    all_uavs.UAV.pResource = nullptr;
    if (serial)
        native->ResourceBarrier(1, &all_uavs);
    native->EndQuery(g_ab_heap, D3D12_QUERY_TYPE_TIMESTAMP, timer);
    native->Dispatch(x, y, z);
    if (serial)
        native->ResourceBarrier(1, &all_uavs);
    native->EndQuery(g_ab_heap, D3D12_QUERY_TYPE_TIMESTAMP, timer + 1);
    state->ab_timers.push_back(timer);
    const std::lock_guard lock(g_ab_mutex);
    g_ab_stamps.push_back({state->ab_frame, state->ab_side, state->ab_crc, timer, x, y, z,
                           !g_ab_foreground.load(std::memory_order_relaxed)});
    return true;
}

// While the performance report measures, a dispatch of one of its passes (perf::pass_of): timestamps right before
// and after it in the report's ring, so its time is its own. As the A/B test's, the add-on dispatches it here (on the
// native list) and tells ReShade to skip the game's call.
bool pass_timed_dispatch(command_list *cmd_list, uint32_t x, uint32_t y, uint32_t z)
{
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || state->pass < 0 || state->frame_begin == UINT64_MAX || g_frame_timer_heap == nullptr ||
        !g_frame_timing.load(std::memory_order_relaxed))
        return false;
    const uint64_t begin = frame_timestamp(cmd_list);
    reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())->Dispatch(x, y, z);
    state->passes.push_back({state->pass, begin, frame_timestamp(cmd_list)});
    return true;
}

void on_bind_pipeline(command_list *cmd_list, pipeline_stage stages, pipeline pipe)
{
    start_frame_timing(cmd_list);
    pipeline replacement = {};
    std::array<pipeline, 4> sets = {};
    std::array<pipeline, 2> ab_pipes = {};
    uint32_t shader_index = UINT32_MAX, crc = 0;
    bool graphics = true;  // every compute pipeline is tracked, so an unknown one is graphics
    bool tracked = false, shaded = false, cloud = false, beam = false;
    uint8_t set_files = 0;
    int pass = -1;
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_pipelines.find(pipe.handle); it != g_pipelines.end())
        {
            tracked = true;
            graphics = it->second.graphics;
            replacement = it->second.replacement;
            sets = it->second.sets;
            set_files = it->second.set_files;
            pass = it->second.pass;
            ab_pipes = it->second.ab;
            shader_index = it->second.shader_index;
            crc = it->second.crc;
            cloud = it->second.cloud_param != UINT32_MAX;
        }
        if (const auto it = g_graphics.find(pipe.handle); it != g_graphics.end())
        {
            shaded = true;
            beam = it->second.beam;
        }
    }
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state != nullptr)
    {
        if (graphics)
        {
            state->graphics = tracked ? pipe : pipeline{};
            state->graphics_any = shaded ? pipe : pipeline{};
            state->beam = beam && replacement.handle == 0;  // (kBeamEntries: its patched shader handles it)
        }
        else
        {
            state->compute = pipe;
            state->compute_bound = pipe;
            state->ab_side = -1;
            state->pass = pass;
            state->tlas_bound = false;
        }
    }
    if (!graphics && replacement.handle != 0 && g_ab_scouting.load(std::memory_order_relaxed))
    {
        const std::lock_guard lock(g_ab_mutex);
        g_ab_bound.insert(pipe.handle);
    }
    // A compute replacement only with the cloud tunables' slot to give it (before_dispatch): until the first present
    // has written one, or if its root signature has no root CBV for it, the game's own pipeline runs.
    if (replacement.handle != 0 && g_enabled.load(std::memory_order_relaxed) &&
        (graphics || (cloud && g_cloud_settings_va.load(std::memory_order_acquire) != 0)))
    {
        // (another of the cloud renderer's sets while its rare features are on: C36, the tilt view, the lights; made in
        // the background the first time, the plain set or the sides one meanwhile)
        if (set_files != 0)
        {
            unsigned use = 0;
            if (const unsigned want = wanted_cloud_set(); want != 0)
            {
                if (sets[want].handle != 0)
                {
                    use = want;
                }
                else
                {
                    if (set_files & (1u << want))
                    {
                        const std::lock_guard lock(g_set_needed_mutex);
                        g_set_needed.emplace(pipe.handle, want);
                        g_set_stale = true;
                    }
                    if (const unsigned fallback = want & ~kLightsSet; fallback != 0 && sets[fallback].handle != 0)
                        use = fallback;  // (the lights wait for theirs: own_lights_active)
                }
                if (use != 0)
                    replacement = sets[use];
            }
            // (every run: the lights stop as soon as their set isn't the one bound)
            g_cloud_set_lights.store((use & kLightsSet) != 0, std::memory_order_relaxed);
            g_cloud_set_frame.store(g_frame.load(std::memory_order_relaxed), std::memory_order_relaxed);
        }
        // (an A/B test: this frame's side)
        if (!graphics && ab_pipes[1].handle != 0 && g_ab_on.load(std::memory_order_relaxed))
        {
            uint64_t frame;
            const int side = ab_side_now(pipe, frame);
            if (ab_pipes[side].handle != 0)
                replacement = ab_pipes[side];
            if (state != nullptr)
            {
                state->ab_side = side;
                state->ab_frame = frame;
                state->ab_crc = crc;
            }
        }
        cmd_list->bind_pipeline(stages, replacement);
        if (!graphics && state != nullptr)
            state->compute_bound = replacement;
        if (g_counting_mod_shaders.load(std::memory_order_relaxed))
        {
            g_mod_shader_runs.fetch_add(1, std::memory_order_relaxed);
            if (shader_index < kModShaderBits)
                g_mod_shaders_ran[shader_index / 64].fetch_or(uint64_t(1) << (shader_index % 64),
                                                              std::memory_order_relaxed);
        }
    }
}

// Common to direct and indirect dispatches: log watched passes and give
// replacements their extra root arguments right before they run.
void before_dispatch(command_list *cmd_list, const std::string &size)
{
    const auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || state->compute.handle == 0)
        return;

    TrackedPipeline info;
    std::array<float, kTunableCount> tunables;
    {
        const std::shared_lock lock(g_mutex);
        const auto it = g_pipelines.find(state->compute.handle);
        if (it == g_pipelines.end() || (!it->second.watched && it->second.replacement.handle == 0))
            return;
        info = it->second;
        tunables = g_effective_tunables;
    }
    if (info.watched)
    {
        log_dispatch(info, size);
        const std::lock_guard lock(g_seen_mutex);
        ++g_dispatch_counts[info.entry];
        if (g_capture.load(std::memory_order_relaxed) == Capture::armed && g_capture_order.size() < 400)
            g_capture_order.push_back(info.entry);
        // the screen size behind captured outputs (8 x 8 threads per group)
        unsigned gx = 0, gy = 0;
        if (sscanf_s(size.c_str(), "%u\t%u", &gx, &gy) == 2)
            g_dispatch_groups[info.entry] = (uint64_t(gy) << 32) | gx;
        if (info.entry == "ch_volumetric_clouds_render")
            g_rendered_frames.fetch_add(1, std::memory_order_relaxed);
    }
    if (info.replacement.handle != 0 && info.mod_param != UINT32_MAX && g_enabled.load(std::memory_order_relaxed))
    {
        // The aircraft's live shadow window: ch_deferred_shadows writes it and
        // ch_volumetric_clouds_render reads it later in the frame, through our
        // buffer, which the game's own barriers don't cover.
        if (g_debug_buffer.handle != 0 && cmd_list->get_device()->get_api() == device_api::d3d12 &&
            (info.entry == "ch_deferred_shadows" || info.entry == "ch_volumetric_clouds_render"))
        {
            D3D12_RESOURCE_BARRIER barrier = {};
            barrier.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
            barrier.UAV.pResource = reinterpret_cast<ID3D12Resource *>(g_debug_buffer.handle);
            reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())->ResourceBarrier(1, &barrier);
        }
        push_mod_args(cmd_list, info, tunables);
        // The cloud tunables' slot, on the native command list: push_mod_args has made info.layout the bound
        // compute signature. (Without the slot, on_bind_pipeline left the game's pipeline bound.)
        const uint64_t cloud = g_cloud_settings_va.load(std::memory_order_acquire);
        if (info.cloud_param != UINT32_MAX && cloud != 0 && cmd_list->get_device()->get_api() == device_api::d3d12)
            reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native())
                ->SetComputeRootConstantBufferView(info.cloud_param, cloud);
        if (g_auto_capture.exchange(false))
            g_auto_capture_due = true;  // first replaced dispatch: capture once automatically
    }
}

void on_bind_viewports(command_list *cmd_list, uint32_t first, uint32_t count, const viewport *viewports)
{
    start_frame_timing(cmd_list);
    if (first != 0 || count == 0)
        return;
    if (auto *state = cmd_list->get_private_data<CommandListState>())
    {
        state->viewport_width = viewports[0].width;
        state->viewport_height = viewports[0].height;
    }
}

// Volumes are rare, so every distinct 3D texture description is logged: the
// weather volume (N x N x 32, its format), the weather maps, noise, LUTs.
// The format is the DXGI_FORMAT value (ReShade's format enum matches it).
void on_init_resource(device *, const resource_desc &desc, const subresource_data *, resource_usage, resource)
{
    if (desc.type != resource_type::texture_3d)
        return;
    char line[128];
    snprintf(line, sizeof(line), "%u\t%u\t%u\t%u\t%u\t0x%x\t%u", desc.texture.width, desc.texture.height,
             unsigned(desc.texture.depth_or_layers), unsigned(desc.texture.levels), unsigned(desc.texture.format),
             unsigned(desc.usage), unsigned(desc.heap));
    {
        const std::lock_guard lock(g_seen_mutex);
        if (!g_seen_textures.insert(line).second)
            return;
    }
    write_line(g_texture_log, line);
}

// Ray tracing (Raytraced Shadows/Reflections): where MSFS builds its
// acceleration structures and traces, relative to the watched passes, for the
// aircraft's shadow on clouds with RT shadows on.
// While a capture is armed they go into the pass order; each new top-level
// address is logged once (up to 32).
std::unordered_set<uint64_t> g_seen_tlas;  // guarded by g_seen_mutex

bool on_build_acceleration_structure(command_list *cmd_list, acceleration_structure_type type,
                                     acceleration_structure_build_flags flags, uint32_t input_count,
                                     const acceleration_structure_build_input *inputs, resource, uint64_t,
                                     resource_view source, resource_view dest, acceleration_structure_build_mode mode)
{
    start_frame_timing(cmd_list);
    const bool top = type == acceleration_structure_type::top_level;
    uint32_t instances = 0;
    for (uint32_t i = 0; top && i < input_count; ++i)
        if (inputs[i].type == acceleration_structure_build_input_type::instances)
            instances += inputs[i].instances.count;
    char line[200];
    snprintf(line, sizeof(line), "%s %s (%u %s) -> 0x%" PRIx64 "%s, cmd %p",
             top ? "TLAS" : "BLAS", mode == acceleration_structure_build_mode::update ? "update" : "build",
             top ? instances : input_count, top ? "instances" : "geometries", dest.handle,
             source.handle != 0 ? " (from a source)" : "", static_cast<void *>(cmd_list));
    bool fresh = false;
    {
        const std::lock_guard lock(g_seen_mutex);
        if (g_capture.load(std::memory_order_relaxed) == Capture::armed && g_capture_order.size() < 400 &&
            (top || g_capture_order.empty() || g_capture_order.back().rfind("BLAS", 0) != 0))
            g_capture_order.push_back(top ? std::string(line) : std::string("BLAS builds"));
        if (top && g_seen_tlas.size() < 32)
            fresh = g_seen_tlas.insert(dest.handle).second;
        if (top)
            ++g_dispatch_counts["TLAS build"];
    }
    if (top && dest.handle != 0)
    {
        g_tlas_va = dest.handle;
        g_tlas_frame = g_frame.load(std::memory_order_relaxed);
        g_tlas_time_ms.store(steady_ms(), std::memory_order_relaxed);
    }
    if (fresh)
        event(reshade::log::level::info, std::string("ray tracing: ") + line + ", flags 0x" +
              std::to_string(static_cast<uint32_t>(flags)));
    return false;
}

bool on_dispatch_rays(command_list *cmd_list, resource, uint64_t, uint64_t, resource, uint64_t, uint64_t, uint64_t,
                      resource, uint64_t, uint64_t, uint64_t, resource, uint64_t, uint64_t, uint64_t, uint32_t width,
                      uint32_t height, uint32_t depth)
{
    start_frame_timing(cmd_list);
    const std::lock_guard lock(g_seen_mutex);
    ++g_dispatch_counts["dispatch_rays"];
    if (g_capture.load(std::memory_order_relaxed) == Capture::armed && g_capture_order.size() < 400)
        g_capture_order.push_back("dispatch_rays " + std::to_string(width) + "x" + std::to_string(height) + "x" +
                                  std::to_string(depth) + ", cmd " +
                                  std::to_string(reinterpret_cast<uintptr_t>(cmd_list) & 0xFFFFFF));
    return false;
}

// Every dispatch in the capture's draw log (the frame's order, compute passes included).
void log_dispatch_draw_log(command_list *cmd_list, const std::string &what)
{
    if (!draw_log_on())
        return;
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr)
        return;
    uint32_t crc = 0;
    std::string entry = "?";
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_compute_shaders.find(state->compute.handle); it != g_compute_shaders.end())
            crc = it->second;
        if (const auto it = g_names.find(crc); it != g_names.end())
            entry = it->second;
    }
    std::string line = "dispatch\t" + hex64(reinterpret_cast<uintptr_t>(cmd_list)) + '\t' +
                       std::to_string(state->draw_index++) + '\t' + what + '\t' + hex32(crc) + '\t' + entry + "\t-\t" +
                       gpu_timestamp(cmd_list, *state);
    const std::lock_guard lock(g_draw_log_mutex);
    if (g_draw_log.size() < kDrawLogMax)
        g_draw_log.push_back(std::move(line));
}

// After ch_deferred_shadows (its own dispatch first, unless the A/B test or the report already made it: done), the
// aircraft lights' shadow maps (lamp_shadows.hlsl), on the native list: one group per lamp, on the same root signature
// and arguments (the mod's constants, the debug buffer, MSFS's TLAS bound for it), then the pass's pipeline again.
// Returns whether it ran (ReShade then skips the game's call).
bool lamp_shadows_after(command_list *cmd_list, uint32_t x, uint32_t y, uint32_t z, bool done)
{
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || !state->tlas_bound || state->compute.handle == 0 || state->compute_bound.handle == 0 ||
        !own_lights_active())
        return false;
    pipeline tracer = {};
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_pipelines.find(state->compute.handle); it != g_pipelines.end())
            tracer = it->second.lamp_shadows;
    }
    if (tracer.handle == 0 || state->compute_bound.handle == state->compute.handle)
        return false;  // (no tracer, or the pass runs stock: its root signature has no TLAS then)
    auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
    if (!done)
        native->Dispatch(x, y, z);
    D3D12_RESOURCE_BARRIER all_uavs = {};
    all_uavs.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
    all_uavs.UAV.pResource = nullptr;
    native->ResourceBarrier(1, &all_uavs);
    native->SetPipelineState(reinterpret_cast<ID3D12PipelineState *>(tracer.handle));
    native->Dispatch(kLampShadowGroups, 1, 1);
    native->ResourceBarrier(1, &all_uavs);
    native->SetPipelineState(reinterpret_cast<ID3D12PipelineState *>(state->compute_bound.handle));
    return true;
}

// After ch_volumetric_clouds_render (its own dispatch first, unless the A/B test or the report already made it:
// done), the airport glow's lattice (glow_lattice.hlsl), on the native list, the same root signature and arguments
// (the mod's constants, the debug buffer, MSFS's Global constants), then the pass's pipeline again: the cloud renderer
// has just written the fog profile, and the merge comes later in the same frame. Only while a glow map is uploaded
// (developers) or the aircraft's lights are on (the profile's resolved cells, C56), and C54 isn't 0. Returns whether it ran (ReShade then skips the game's call).
bool glow_lattice_after(command_list *cmd_list, uint32_t x, uint32_t y, uint32_t z, bool done)
{
    const bool resolve = g_fog_resolved.load(std::memory_order_relaxed) && own_lights_active();
    if (!(g_glow_on.load(std::memory_order_relaxed) || resolve) || !g_glow_lattice.load(std::memory_order_relaxed) ||
        g_debug_view.handle == 0 || cmd_list->get_device()->get_api() != device_api::d3d12)
        return false;
    auto *state = cmd_list->get_private_data<CommandListState>();
    if (state == nullptr || state->compute.handle == 0 || state->compute_bound.handle == 0 ||
        state->compute_bound.handle == state->compute.handle)
        return false;  // (the pass runs stock: its arguments aren't the mod's)
    pipeline lattice = {};
    {
        const std::shared_lock lock(g_mutex);
        if (const auto it = g_pipelines.find(state->compute.handle);
            it != g_pipelines.end() && it->second.mod_param != UINT32_MAX)
            lattice = it->second.glow_lattice;
    }
    if (lattice.handle == 0)
        return false;
    auto *native = reinterpret_cast<ID3D12GraphicsCommandList *>(cmd_list->get_native());
    if (!done)
        native->Dispatch(x, y, z);
    D3D12_RESOURCE_BARRIER all_uavs = {};
    all_uavs.Type = D3D12_RESOURCE_BARRIER_TYPE_UAV;
    all_uavs.UAV.pResource = nullptr;
    native->ResourceBarrier(1, &all_uavs);
    log_dispatch_draw_log(cmd_list, "the glow's lattice: " + std::to_string(kGlowLatticeGroupsX) + " x " +
                                        std::to_string(kGlowLatticeGroupsY) + " x 1 groups");
    native->SetPipelineState(reinterpret_cast<ID3D12PipelineState *>(lattice.handle));
    native->Dispatch(kGlowLatticeGroupsX, kGlowLatticeGroupsY, 1);
    native->ResourceBarrier(1, &all_uavs);
    native->SetPipelineState(reinterpret_cast<ID3D12PipelineState *>(state->compute_bound.handle));
    log_dispatch_draw_log(cmd_list, "(after the glow's lattice)");
    return true;
}

bool on_dispatch(command_list *cmd_list, uint32_t x, uint32_t y, uint32_t z)
{
    start_frame_timing(cmd_list);
    log_dispatch_draw_log(cmd_list, std::to_string(x) + " x " + std::to_string(y) + " x " + std::to_string(z) +
                                        " groups");
    before_dispatch(cmd_list, std::to_string(x) + '\t' + std::to_string(y) + '\t' + std::to_string(z));
    const bool done = ab_timed_dispatch(cmd_list, x, y, z) || pass_timed_dispatch(cmd_list, x, y, z);
    return lamp_shadows_after(cmd_list, x, y, z, done) || glow_lattice_after(cmd_list, x, y, z, done) || done;
}

// Draws with a tracked graphics pipeline bound are logged, and replacements
// get the tunables. The game sets its root signature (and root arguments)
// before drawing, so pushing here, not at bind time, is what survives.
// Cheap check first: this runs for every draw call in the frame.
bool tracked_graphics_bound(command_list *cmd_list)
{
    const auto *state = cmd_list->get_private_data<CommandListState>();
    return state != nullptr && state->graphics.handle != 0;
}

void before_draw(command_list *cmd_list, const std::string &size)
{
    const auto *state = cmd_list->get_private_data<CommandListState>();
    TrackedPipeline info;
    std::array<float, kTunableCount> tunables;
    {
        const std::shared_lock lock(g_mutex);
        const auto it = g_pipelines.find(state->graphics.handle);
        if (it == g_pipelines.end())
            return;
        info = it->second;
        tunables = info.radar ? g_effective_radar_tunables : g_effective_tunables;  // R0..R13 for the radar
    }
    // The viewport gives the target size: for the radar, the display's resolution.
    // (Not the forward pass's draws: every mesh is a new size.)
    if (info.fog_mode == 0)
    {
        char viewport[48];
        snprintf(viewport, sizeof(viewport), ", viewport %.0fx%.0f", state->viewport_width, state->viewport_height);
        log_dispatch(info, size + viewport);
    }
    {
        const std::lock_guard lock(g_seen_mutex);
        ++g_dispatch_counts[info.entry];
    }
    if (info.replacement.handle != 0 && info.mod_param != UINT32_MAX && g_enabled.load(std::memory_order_relaxed))
    {
        push_mod_args(cmd_list, info, tunables);
        if (info.radar && g_auto_capture_radar.exchange(false))
        {
            g_capture_radar_due = true;
            g_auto_capture_due = true;  // radar first switched on: capture what it sees
        }
    }
}

// Whether to skip this draw: the sim's light beams while the mod's own lights run (the draw log still lists them).
bool skip_beam(command_list *cmd_list)
{
    if (!own_lights_active())
        return false;
    const auto *state = cmd_list->get_private_data<CommandListState>();
    return state != nullptr && state->beam;
}

bool on_draw(command_list *cmd_list, uint32_t vertices, uint32_t instances, uint32_t, uint32_t)
{
    start_frame_timing(cmd_list);
    if (draw_log_on())
        log_draw(cmd_list, std::to_string(vertices) + " vertices x" + std::to_string(instances));
    if (skip_beam(cmd_list))
        return true;
    if (tracked_graphics_bound(cmd_list))
        before_draw(cmd_list, "draw\t" + std::to_string(vertices) + " vertices\t" + std::to_string(instances) +
                    " instances");
    return false;
}

bool on_draw_indexed(command_list *cmd_list, uint32_t indices, uint32_t instances, uint32_t, int32_t, uint32_t)
{
    start_frame_timing(cmd_list);
    if (draw_log_on())
        log_draw(cmd_list, std::to_string(indices) + " indices x" + std::to_string(instances));
    if (skip_beam(cmd_list))
        return true;
    if (tracked_graphics_bound(cmd_list))
        before_draw(cmd_list, "draw_indexed\t" + std::to_string(indices) + " indices\t" +
                    std::to_string(instances) + " instances");
    return false;
}

bool on_draw_or_dispatch_indirect(command_list *cmd_list, indirect_command type, resource, uint64_t, uint32_t count,
                                  uint32_t)
{
    start_frame_timing(cmd_list);
    if (type == indirect_command::dispatch)
    {
        log_dispatch_draw_log(cmd_list, "indirect x" + std::to_string(count));
        before_dispatch(cmd_list, "indirect\tx" + std::to_string(count) + '\t');
    }
    else if (type == indirect_command::draw || type == indirect_command::draw_indexed)
    {
        if (draw_log_on())
            log_draw(cmd_list, "indirect x" + std::to_string(count));
        if (skip_beam(cmd_list))
            return true;
        if (tracked_graphics_bound(cmd_list))
            before_draw(cmd_list, "draw_indirect\tx" + std::to_string(count) + '\t');
    }
    return false;
}

void on_execute_command_list(command_queue *queue, command_list *cmd_list)
{
    if (g_timer_frequency.load(std::memory_order_relaxed) == 0 &&
        (queue->get_type() & command_queue_type::graphics) == command_queue_type::graphics)
        g_timer_frequency = queue->get_timestamp_frequency();
    if (g_frame_timing.load(std::memory_order_relaxed))
        if (const auto *state = cmd_list->get_private_data<CommandListState>();
            state != nullptr && state->frame_end != UINT64_MAX)
        {
            const std::lock_guard lock(g_frame_timer_mutex);
            g_frame_lists[g_frame.load(std::memory_order_relaxed)].push_back(
                {state->frame_begin, state->frame_end, reinterpret_cast<ID3D12CommandQueue *>(queue->get_native()),
                 state->passes});
            g_gpu_counts.lists += 1;
        }
    if (!draw_log_on())
        return;
    const std::lock_guard lock(g_draw_log_mutex);
    if (g_draw_log.size() < kDrawLogMax)
        g_draw_log.push_back("execute\t" + hex64(reinterpret_cast<uintptr_t>(cmd_list)) + "\t-\tqueue " +
                             hex64(reinterpret_cast<uintptr_t>(queue)));
}

// Once per frame: tunables.ini with the weather feed's smoothed values blended
// in by T13 (weather_feed.h). Shaders get these, never g_tunables directly.
void update_effective_tunables()
{
    static auto last = std::chrono::steady_clock::now();
    const auto now = std::chrono::steady_clock::now();
    const float dt = std::chrono::duration<float>(now - last).count();
    last = now;
    std::array<float, kTunableCount> ini, radar;
    std::array<float, kCloudTunableCount> cloud;
    float ozone_setting;
    {
        const std::shared_lock lock(g_mutex);
        ini = g_tunables;
        radar = g_radar_tunables;
        cloud = g_cloud_tunables;
        ozone_setting = g_ozone_setting;
    }
    const auto effective = weather::apply(ini, dt);
    // Ozone: T14's fixed column, else the climatology (300 DU until the feed has the aircraft).
    const float du = ozone_setting > 0.0f ? ozone_setting : weather::ozone_du();
    g_ozone_scale.store(std::clamp((std::isfinite(du) ? du : static_cast<float>(ozone::kReferenceDu)) /
                                       static_cast<float>(ozone::kReferenceDu), 0.25f, 2.0f),
                        std::memory_order_relaxed);
    if (radar[4] <= 0.0f)  // R4 = 0: freezing level from the METAR temperature
    {
        const float level = weather::freezing_level_m();
        radar[4] = std::isfinite(level) ? level : kFallbackFreezingLevel;
    }
    if (const weather::AircraftRadar aircraft = weather::aircraft_radar(); aircraft.valid)
        radar[2] += aircraft.tilt_deg;  // the PMDG 737's tilt knob; R2 is then an offset
    // The aircraft's shadow on clouds: C13-C15 from SimConnect. C15 is the span
    // in the cockpit view (the drawn silhouette may stand in), minus the span
    // outside it (only the sun's shadow map), 0 without the feed. C12
    // (darkness) stays the ini's.
    const weather::AircraftShadow aircraft = weather::aircraft_shadow();
    const bool drawn = aircraft.valid && aircraft.cockpit;
    cloud[13] = drawn ? aircraft.heading_from_sun : 0.0f;
    cloud[14] = drawn ? aircraft.bank : 0.0f;
    cloud[15] = aircraft.valid ? (aircraft.cockpit ? aircraft.span_m : -aircraft.span_m) : 0.0f;
    // METAR anchoring: C20 (strength) and C21 (radius) are the ini's; the
    // stations go to the generator as a table (upload_anchor_table).
    g_storms_off.store(!(cloud[32] > 0.0f), std::memory_order_relaxed);
    g_fog_tint.store(cloud[35] > 0.0f, std::memory_order_relaxed);
    g_forward_fog_off.store(cloud[35] < 0.0f, std::memory_order_relaxed);
    cloud[35] = g_cloud_plane_light.load(std::memory_order_relaxed);  // (C35 itself goes no further; no cloud shader read its slot)
    // Rising air goes to the generator as C30's slot < 0: the render shaders read max(C30, 0). C30 > 0 (finer
    // billows, tunables.ini only) wins.
    if (!(cloud[30] > 0.0f) && g_cloud_tops.load(std::memory_order_relaxed) == 2)
        cloud[30] = -1.0f;
    // The clouds' density (C47) in C16's slot, at least kCloudDensityLeast (its 0: the softest shell); 0 (the sim's
    // clouds, and C34's structure goes with it) while it's off for now (its hotkey; tunables.ini keeps the setting);
    // the day's temperature factor in C33's, 0 (the shaders take 1) without a METAR.
    cloud[16] = g_cloud_fog_off.load(std::memory_order_relaxed)
                    ? 0.0f
                    : std::max(g_cloud_density.load(std::memory_order_relaxed), kCloudDensityLeast);
    const float water = weather::cloud_water_factor();
    cloud[33] = std::isfinite(water) ? water : 0.0f;

    const std::unique_lock lock(g_mutex);
    g_effective_tunables = effective;
    g_effective_radar_tunables = radar;
    g_effective_cloud_tunables = cloud;
}

// The presets the app lists, the one the settings are, as of the files' stamp, and why its last preset
// request failed (present thread only).
std::vector<std::string> g_preset_names;
std::map<std::string, std::vector<std::string>> g_presets_missing;
settings::presets::Current g_preset_current;
std::string g_presets_stamp;
std::string g_preset_note;
// Community Presets: the look of the preset the app asked for, to share (JSON {"n", "name", "values"}; "" for none),
// and how many were asked for (n: the app knows the answer to its own request).
std::string g_preset_export;
unsigned g_preset_exports = 0;

// The EFB app's performance report (perf_report.h). Present thread.
perf::Measurement g_measurement;
std::string g_report_system;            // perf::system_json, taken when the last measurement started
bool g_report_asked = false;            // the app asked for one: the state carries the report
std::optional<bool> g_measure_request;  // the app's last start (true) or stop (false), for on_present
HMODULE g_reshade_module = nullptr;

// A JSON string's content (quotes and backslashes escaped).
std::string json_text(const std::string &text)
{
    std::string out;
    for (const char c : text)
        out += c == '"' || c == '\\' ? std::string("\\") + c : std::string(1, c);
    return out;
}

// ---------------------------------------------------------------- hotkeys (hotkeys.h)

double seconds_now()
{
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

// "toggle Ctrl+Shift+F9, reload ..., cloudFog none", for the log.
std::string hotkeys_summary()
{
    std::string keys;
    for (int a = 0; a < hotkeys::kActions; ++a)
        if (g_developer || !hotkeys::kDeveloperOnly[a])
            keys += std::string(keys.empty() ? "" : ", ") + hotkeys::kNames[a] + ' ' +
                    (g_hotkeys[a].none() ? "none" : hotkeys::text(g_hotkeys[a]));
    return keys;
}

void save_hotkeys(const std::string &why)
{
    const fs::path path = hotkeys_path();
    const std::string keys = hotkeys_summary();
    if (hotkeys::save(path, g_hotkeys))
        event(reshade::log::level::info, "hotkeys (" + why + "): " + keys + ", saved to " + path.string());
    else
        event(reshade::log::level::warning, "hotkeys (" + why + "): " + keys + "; couldn't save them to " +
              path.string());
}

void set_cloud_fog_off(bool off, const std::string &by)
{
    if (g_cloud_fog_off.exchange(off) != off)
        event(reshade::log::level::info, std::string("clouds' density ") + (off ? "the sim's for now" : "on again") +
              " (" + by + ")");
}

// Glass Cockpit DLSS Fix's hotkeys while it's loaded (hotkeys.h), from what its log gained since the last
// look, every 10 s at most.
void refresh_other_hotkeys()
{
    using namespace std::chrono_literals;
    static std::chrono::steady_clock::time_point last;
    static uintmax_t offset = 0;
    const auto now = std::chrono::steady_clock::now();
    if (last != std::chrono::steady_clock::time_point{} && now - last < 10s)
        return;
    last = now;
    const HMODULE module = GetModuleHandleA(hotkeys::kGlassFixModule);
    if (module == nullptr)
    {
        g_other_hotkeys.clear();
        return;
    }
    wchar_t path[MAX_PATH] = L"";
    if (GetModuleFileNameW(module, path, MAX_PATH) == 0)
        return;
    const fs::path log = fs::path(path).parent_path() / hotkeys::kGlassFixLog;
    std::error_code ec;
    const uintmax_t size = fs::file_size(log, ec);
    if (!ec && size < offset)  // (a new log: the sim started again)
    {
        g_glass_fix = {};
        offset = 0;
    }
    if (!ec && size > offset)
    {
        std::ifstream in(log, std::ios::binary);
        in.seekg(static_cast<std::streamoff>(offset));
        std::string text(static_cast<size_t>(size - offset), '\0');
        in.read(text.data(), static_cast<std::streamsize>(text.size()));
        text.resize(static_cast<size_t>(in.gcount()));
        offset += text.size();
        g_glass_fix.scan(text);
    }
    g_other_hotkeys = g_glass_fix.others();
}

// The state the EFB app's settings show (settings_bridge.h): tunables.ini's T
// and C values, the atmosphere tunables the shaders get (TE, rounded: they
// drift while the METAR's haze is smoothed in), the Ctrl+Shift+F9 switch, the
// METAR's haze in a line, the add-on's version, the presets and the one the
// settings are (listed and matched again when a file changed); not saved while
// changes wait to be saved into tunables.ini (`pending`).
std::string settings_state(bool pending)
{
    const fs::path dir = presets_dir(), tunables = tunables_path();
    if (std::string stamp = settings::presets::stamp(dir, tunables); stamp != g_presets_stamp)
    {
        g_presets_stamp = std::move(stamp);
        g_preset_names = settings::presets::list(dir);
        g_presets_missing = settings::presets::missing(dir, known_tunable);
        g_preset_current = settings::presets::current(dir, tunables, known_tunable);
    }
    std::string presets = "[";
    for (const std::string &name : g_preset_names)
        presets += (presets.size() > 1 ? ",\"" : "\"") + json_text(name) + "\"";
    presets += "]";
    std::string missing = "{";
    for (const auto &[name, keys] : g_presets_missing)
    {
        missing += (missing.size() > 1 ? ",\"" : "\"") + json_text(name) + "\":[";
        for (size_t i = 0; i < keys.size(); ++i)
            missing += (i > 0 ? ",\"" : "\"") + keys[i] + "\"";
        missing += "]";
    }
    missing += "}";
    std::array<float, kTunableCount> ini, effective;
    // (+ C36, the plane-cloud light, for its slider; C39, the aircraft lights' switch; C45, soft edges, for the app's
    // reset; C46, the fill-in's switch; C47, the clouds' density; C60, the airport lights' brightness; C64, their glow in
    // fog; null between: not the app's)
    std::array<float, kLightFogKey + 1> cloud;
    cloud.fill(std::numeric_limits<float>::quiet_NaN());
    float ozone_setting;
    {
        const std::shared_lock lock(g_mutex);
        ini = g_tunables;
        effective = g_effective_tunables;
        std::copy(g_cloud_tunables.begin(), g_cloud_tunables.end(), cloud.begin());
        ozone_setting = g_ozone_setting;
    }
    cloud[kCloudTunableCount] = g_cloud_plane_light.load(std::memory_order_relaxed);
    cloud[kSolidEdgeKey] = g_solid_edge.load(std::memory_order_relaxed);
    cloud[kCloudFillKey] = g_cloud_fill_setting.load(std::memory_order_relaxed);
    cloud[kCloudDensityKey] = g_cloud_density.load(std::memory_order_relaxed);
    cloud[kOwnLightsKey] = g_own_lights_setting.load(std::memory_order_relaxed);
    cloud[kLightModeKey] = float(g_light_mode.load(std::memory_order_relaxed));
    cloud[kLightFogKey] = g_light_fog.load(std::memory_order_relaxed) ? 1.0f : 0.0f;
    // (MSFS builds its ray-tracing scene: Raytraced Shadows on; the aircraft lights' switch needs it)
    const bool ray_tracing = g_tlas_va.load(std::memory_order_relaxed) != 0 &&
                             steady_ms() - g_tlas_time_ms.load(std::memory_order_relaxed) <= kRayTracingShownMs;
    // (by index: T14, the ozone column, and T15, the haze field, which the app doesn't set but its performance
    // report lists when they differ from the defaults; T16, the haze strength)
    std::array<float, kTunableCount + 3> shown = {};
    std::copy(ini.begin(), ini.end(), shown.begin());
    shown[14] = ozone_setting;
    shown[15] = weather::haze_field() ? 1.0f : 0.0f;
    shown[16] = weather::haze_strength();
    const auto list = [](const auto &values, bool rounded) {
        std::string s = "[";
        for (const float v : values)
        {
            if (!std::isfinite(v))
            {
                s += (s.size() > 1 ? ",null" : "null");
                continue;
            }
            char buf[32];
            if (rounded)
                snprintf(buf, sizeof(buf), "%.3g", v);
            s += (s.size() > 1 ? "," : "") + (rounded ? std::string(buf) : settings::format(v));
        }
        return s + "]";
    };
    return std::string("{\"enabled\":") + (g_enabled ? "true" : "false") + ",\"T\":" + list(shown, false) +
           ",\"C\":" + list(cloud, false) + ",\"TE\":" + list(effective, true) + ",\"weather\":\"" +
           json_text(weather::summary()) + "\",\"metarSource\":\"" + json_text(weather::metar_source()) +
           "\",\"version\":\"" ATMOSPHEREMOD_VERSION "\",\"presets\":" + presets +
           ",\"preset\":\"" + json_text(g_preset_current.name) + "\",\"presetSaved\":" +
           (g_preset_current.saved && !pending ? "true" : "false") + ",\"presetsMissing\":" + missing +
           ",\"presetNote\":\"" + json_text(g_preset_note) + "\"" +
           ",\"presetExport\":" + (g_preset_export.empty() ? std::string("null") : g_preset_export) +
           (g_report_asked ? ",\"report\":" + perf::state_json(g_measurement, perf::Clock::now(), g_report_system)
                           : std::string()) +
           ",\"hotkeys\":" + hotkeys::json(g_hotkeys, g_developer) + ",\"learning\":\"" +
           (g_hotkey_learner.action() >= 0 ? hotkeys::kNames[g_hotkey_learner.action()] : "") +
           "\",\"hotkeyNote\":\"" + json_text(g_hotkey_learner.note()) + "\",\"cloudFogOff\":" +
           (g_cloud_fog_off.load(std::memory_order_relaxed) ? "true" : "false") +
           ",\"rayTracing\":" + (ray_tracing ? "true" : "false") +
           ",\"otherHotkeys\":" + hotkeys::json(g_other_hotkeys) + "}";
}

// The app's preset requests (settings_bridge.h presets): saved, loaded or deleted, in the event log;
// why one failed in g_preset_note. Returns whether a preset was loaded (tunables.ini changed: reload).
bool apply_preset_requests(const settings::Requests &requests)
{
    namespace presets = settings::presets;
    const fs::path dir = presets_dir(), tunables = tunables_path();
    bool loaded = false;
    std::string error, done;
    g_preset_note.clear();
    if (requests.save_preset)
    {
        if (presets::save(dir, *requests.save_preset, tunables, error))
            done += " saved \"" + presets::valid_name(*requests.save_preset) + "\"";
        else
            g_preset_note = error;
    }
    if (requests.load_preset)
    {
        if (const size_t n = presets::load(dir, *requests.load_preset, tunables, known_tunable, requests.discard,
                                           requests.fill, error))
        {
            loaded = true;
            done += " loaded \"" + presets::valid_name(*requests.load_preset) + "\" (" + std::to_string(n) +
                    " settings" +
                    (requests.fill == settings::Fill::defaults ? ", the ones it lacked added from Default"
                     : requests.fill == settings::Fill::current ? ", the ones it lacked added from the settings before"
                                                                : "") +
                    (requests.discard ? ", the settings before not saved" : "") + ")";
        }
        else
            g_preset_note = error;
    }
    if (requests.delete_preset)
    {
        if (presets::remove(dir, *requests.delete_preset, error))
            done += " deleted \"" + presets::valid_name(*requests.delete_preset) + "\"";
        else
            g_preset_note = error;
    }
    // Community Presets: a preset's look for the app to share; a shared one added
    if (requests.export_preset)
    {
        const std::vector<settings::Change> look = presets::look(dir, *requests.export_preset, known_tunable, error);
        std::string values;
        for (const settings::Change &c : look)
            values += (values.empty() ? "\"" : ",\"") + std::string(1, c.prefix) + std::to_string(c.index) + "\":" +
                      settings::format(c.value);
        g_preset_export = look.empty() ? std::string()
                                       : "{\"n\":" + std::to_string(++g_preset_exports) + ",\"name\":\"" +
                                             json_text(presets::valid_name(*requests.export_preset)) +
                                             "\",\"values\":{" + values + "}}";
        if (look.empty())
            g_preset_note = error;
        else
            done += " exported \"" + presets::valid_name(*requests.export_preset) + "\" (" +
                    std::to_string(look.size()) + " settings) to share";
    }
    if (requests.add_preset)
    {
        const std::string name = presets::add_shared(dir, requests.add_preset->first, requests.add_preset->second,
                                                     tunables, known_tunable, error);
        if (!name.empty())
        {
            g_preset_note = "Added \"" + name + "\" from Community Presets";
            done += " added \"" + name + "\" from Community Presets";
        }
        else
            g_preset_note = error;
    }
    event(reshade::log::level::info, "presets (" + dir.string() + "):" + done +
          (g_preset_note.empty() ? "" : " " + g_preset_note));
    return loaded;
}

// The app's preset import (settings_bridge.h presets::import): a file dialog over the sim's window
// (file_dialog.h), then the file chosen added as a preset; what happened in g_preset_note and the event
// log. Returns whether the note changed (publish).
bool sync_import(bool asked, void *window)
{
    if (asked)
    {
        if (!file_dialog::open(window))
            return false;  // (it's open: its note stands)
        g_preset_note = "Choose the file in the window that opened";
        return true;
    }
    const std::optional<fs::path> chosen = file_dialog::take();
    if (!chosen)
        return false;
    const std::u8string from = chosen->u8string();
    std::string error, name;
    if (!chosen->empty())
        name = settings::presets::import(presets_dir(), *chosen, known_tunable, error);
    g_preset_note = chosen->empty() ? "" : !name.empty() ? "Imported \"" + name + "\"" : error;
    event(reshade::log::level::info, "presets: import " +
          (chosen->empty() ? std::string("cancelled") : std::string(from.begin(), from.end()) + ": " + g_preset_note));
    return true;
}

// The EFB app's settings: applies what it asked for, saves the changes into
// tunables.ini once they have rested for a second (at once before a reload or
// a preset request: a preset saves what the app shows, a load starts from it),
// handles its presets (an import's dialog owned by `window`, the game's), and
// publishes the state it shows, twice a second. Returns whether to reload
// (Ctrl+Shift+F10 pressed, the app's Reload button, or a preset loaded).
// The app's hotkey requests (settings_bridge.h): learning one, setting or clearing them (refused, with a
// note, for keys another of the mod's actions has, or that can't be a hotkey), the in-cloud fog's switch.
// Returns whether any came.
bool apply_hotkey_requests(const settings::Requests &requests)
{
    if (requests.learn_hotkey)
    {
        if (const int a = hotkeys::action(*requests.learn_hotkey); a >= 0)
            g_hotkey_learner.start(a, seconds_now());
        else
            g_hotkey_learner.cancel();
    }
    bool changed = false;
    for (const auto &[name, text] : requests.set_hotkeys)
    {
        const int a = hotkeys::action(name);
        const std::optional<hotkeys::Key> key = hotkeys::parse(text);
        if (a < 0 || !key)
            continue;
        if (g_hotkey_learner.action() >= 0)
            g_hotkey_learner.cancel();
        if (!key->none() && !hotkeys::usable(*key))
        {
            g_hotkey_learner.set_note("unusable:" + hotkeys::text(*key));
            continue;
        }
        int taken = -1;
        for (int b = 0; b < hotkeys::kActions; ++b)
            if (b != a && !key->none() && g_hotkeys[b] == *key)
                taken = b;
        if (taken >= 0)
        {
            g_hotkey_learner.set_note(std::string("taken:") + hotkeys::kNames[taken]);
            continue;
        }
        changed = changed || !(g_hotkeys[a] == *key);
        g_hotkeys[a] = *key;
        g_hotkey_learner.set_note((key->none() ? "cleared:" : "set:") + name);
    }
    if (changed)
        save_hotkeys("EFB app");
    if (requests.cloud_fog_off)
        set_cloud_fog_off(*requests.cloud_fog_off, "EFB app");
    return requests.learn_hotkey || !requests.set_hotkeys.empty() || requests.cloud_fog_off;
}

// The EFB app's settings are synced by one thread at a time: with a second window (its own ReShade runtime) two
// threads come to on_present, and on 10 Dec 2026 both saved in the same millisecond: one save failed. The other
// thread doesn't wait (on_present); what its hotkeys asked for is in the two flags until a sync takes it.
std::mutex g_settings_mutex;
settings::Unsaved g_unsaved;                                   // (guarded by g_settings_mutex)
std::atomic<bool> g_reload_due{false}, g_publish_due{false};  // the reload hotkey; a hotkey changed what the app shows

// The app's values into the live settings. Returns those that are settings it may change.
std::vector<settings::Change> apply_changes(const std::vector<settings::Change> &changes)
{
    std::vector<settings::Change> applied;
    const std::unique_lock lock(g_mutex);
    for (const settings::Change &c : changes)
    {
        if (c.prefix == 'T' && c.index < kTunableCount)
            g_tunables[c.index] = c.value;
        else if (c.prefix == 'T' && c.index == 16)
            weather::set_haze_strength(c.value);
        else if (c.prefix == 'C' && c.index < kCloudTunableCount && (c.index < 13 || c.index > 15))  // (C13-C15: ours)
            g_cloud_tunables[c.index] = c.value;
        else if (c.prefix == 'C' && c.index == 36)  // (the plane-cloud light, Sun-facing cloud sides)
            g_cloud_plane_light.store(std::clamp(c.value, 0.0f, 1.0f), std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kSolidEdgeKey)  // (soft cloud edges: the app's reset)
            g_solid_edge.store(std::clamp(c.value, 0.0f, 4000.0f), std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kCloudFillKey)  // (the clouds' fill-in, Fix pixelated clouds issue)
            g_cloud_fill_setting.store(c.value, std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kCloudDensityKey)  // (Cloud density)
            g_cloud_density.store(std::clamp(c.value, 0.0f, kCloudDensityMax), std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kOwnLightsKey)  // (Aircraft lights in cloud)
            g_own_lights_setting.store(c.value, std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kLightModeKey)  // (Airport light brightness)
            g_light_mode.store(std::clamp(int(std::lround(c.value)), 0, 6), std::memory_order_relaxed);
        else if (c.prefix == 'C' && c.index == kLightFogKey)  // (Airport lights in fog)
            g_light_fog.store(c.value > 0.0f, std::memory_order_relaxed);
        else
            continue;
        applied.push_back(c);
    }
    // (the fill-in's flags: C46, and C0 as Mod Clouds; the lights' switch: C39, and C0)
    g_cloud_fill.store(cloud_fill_bits(g_cloud_fill_setting.load(std::memory_order_relaxed), g_cloud_tunables[0]),
                       std::memory_order_relaxed);
    g_own_lights.store(own_lights_bits(g_own_lights_setting.load(std::memory_order_relaxed), g_cloud_tunables[0]),
                       std::memory_order_relaxed);
    return applied;
}

// `now_changed`: publish the state at once (a hotkey changed something it shows). The caller holds
// g_settings_mutex.
bool sync_settings(bool reload_key, void *window, bool now_changed)
{
    using namespace std::chrono_literals;
    static auto last_publish = std::chrono::steady_clock::now();
    const auto now = std::chrono::steady_clock::now();
    const settings::Requests requests = settings::take();
    const bool hotkey_requests = apply_hotkey_requests(requests);
    if (requests.reload)
        event(reshade::log::level::info, "reload asked for by the EFB app");
    const bool flush = reload_key || requests.reload;
    if (requests.measure)
        g_measure_request = requests.measure;
    // (the user's own switching ends a measurement, and the switch stays as they set it)
    if (requests.enabled && g_measurement.running())
    {
        g_measurement.stop();
        event(reshade::log::level::info, "performance report: stopped (the mod switched in the EFB app)");
    }
    if (requests.enabled && *requests.enabled != g_enabled)
    {
        g_enabled = *requests.enabled;
        event(reshade::log::level::info, g_enabled ? "replacements ON (EFB app)" : "replacements OFF (EFB app)");
    }
    if (!requests.set.empty())
        for (const settings::Change &c : apply_changes(requests.set))
            g_unsaved.add(c, now);
    const bool preset = requests.save_preset || requests.load_preset || requests.delete_preset ||
                        requests.export_preset || requests.add_preset;
    if (!g_unsaved.empty() && (flush || preset || g_unsaved.due(now)))
    {
        const fs::path path = tunables_path();
        const size_t count = g_unsaved.changes().size();
        if (g_unsaved.save(path, now))
            event(reshade::log::level::info, "saved " + std::to_string(count) +
                  " setting change(s) from the EFB app to " + path.string());
        else if (g_unsaved.failures() == 1)
            event(reshade::log::level::warning, "couldn't save " + std::to_string(count) +
                  " setting change(s) from the EFB app to " + path.string() + ": kept, tried again every few seconds");
    }
    // (a preset request needs the settings the app shows in tunables.ini: a save copies it, a load replaces it)
    bool loaded = false;
    if (preset && !g_unsaved.empty())
    {
        g_preset_note = "Couldn't write tunables.ini: nothing done. Try again in a moment";
        event(reshade::log::level::warning, "presets: " + g_preset_note);
    }
    else if (preset)
        loaded = apply_preset_requests(requests);
    const bool imported = sync_import(requests.import_preset, window);
    if (!requests.set.empty() || requests.enabled || requests.measure || preset || imported || hotkey_requests ||
        now_changed || now - last_publish >= 500ms)
    {
        last_publish = now;
        refresh_other_hotkeys();
        settings::publish(settings_state(!g_unsaved.empty()));
    }
    return flush || loaded;
}

// The EFB app's performance report (perf_report.h): starts or stops a
// measurement when the app asks, and switches the mod as it goes; afterwards
// the switch is as it was, and the result is in the event log.
// The performance report's GPU times: the frame now presented is filed under the
// part it's measured in (the lists executed from now on are rendered with the
// switch frame() just set), and the frames kFrameTimerDelay ago, whose lists the
// GPU has run, go to the measurement with their GPU time.
void time_gpu_frames(uint64_t frame)
{
    const bool on = g_measurement.running() && g_frame_timer_heap != nullptr && g_debug_device != nullptr;
    if (on != g_frame_timing.exchange(on))
    {
        const std::lock_guard lock(g_frame_timer_mutex);
        g_frame_lists.clear();
        g_frame_phase.clear();
        if (on)
        {
            g_gpu_counts = {};
            g_gpu_counts.stamps_at_start = g_frame_timer_next.load();
        }
    }
    if (!on)
        return;
    const perf::Phase phase = g_measurement.phase();
    std::vector<std::pair<perf::Phase, std::vector<TimedList>>> ready;
    {
        const std::lock_guard lock(g_frame_timer_mutex);
        if (phase == perf::Phase::on || phase == perf::Phase::off || phase == perf::Phase::on2)
            g_frame_phase[frame] = phase;
        while (!g_frame_lists.empty() && g_frame_lists.begin()->first + kFrameTimerDelay <= frame)
        {
            auto node = g_frame_lists.extract(g_frame_lists.begin());
            g_gpu_counts.frames_ready += 1;
            if (const auto it = g_frame_phase.find(node.key()); it != g_frame_phase.end())
                ready.emplace_back(it->second, std::move(node.mapped()));
            else
                g_gpu_counts.frames_outside += 1;
        }
        g_frame_phase.erase(g_frame_phase.begin(),
                            g_frame_phase.lower_bound(frame > kFrameTimerDelay ? frame - kFrameTimerDelay : 0));
    }
    if (ready.empty())
        return;
    void *mapped = nullptr;
    if (!g_debug_device->map_buffer_region(g_frame_timer_readback, 0, uint64_t(kFrameTimers) * 8,
                                           map_access::read_only, &mapped) ||
        mapped == nullptr)
        return;
    const auto *ticks = static_cast<const uint64_t *>(mapped);
    const uint64_t taken = g_frame_timer_next.load();
    // Each queue's clock against the CPU's, now (the frames are ~8 frames old: the
    // clocks don't drift apart in that time): a timestamp t is at
    // cpu + (t - gpu) / frequency on the CPU's clock.
    struct QueueClock
    {
        uint64_t frequency = 0, gpu = 0, cpu = 0;
    };
    std::unordered_map<ID3D12CommandQueue *, QueueClock> clocks;
    LARGE_INTEGER qpc_frequency = {};
    QueryPerformanceFrequency(&qpc_frequency);
    const auto clock_of = [&](ID3D12CommandQueue *queue) -> const QueueClock * {
        auto [it, added] = clocks.try_emplace(queue);
        if (added && queue != nullptr &&
            (FAILED(queue->GetTimestampFrequency(&it->second.frequency)) ||
             FAILED(queue->GetClockCalibration(&it->second.gpu, &it->second.cpu))))
            it->second.frequency = 0;
        return it->second.frequency > 0 ? &it->second : nullptr;
    };
    const double qpc_ms = 1000.0 / double(qpc_frequency.QuadPart);
    struct TimedFrame
    {
        perf::Phase measured_in;
        double ms;
        perf::PassTimes passes;
    };
    std::vector<TimedFrame> timed;
    {
        const std::lock_guard lock(g_frame_timer_mutex);
        for (auto &[measured_in, lists] : ready)
        {
            std::vector<std::pair<double, double>> spans;
            perf::PassTimes passes = {};
            bool fresh = true, run = true, valid = true, clocked = true;
            for (const TimedList &l : lists)
            {
                fresh = fresh && taken - l.begin < kFrameTimers - 1024;  // (its slots not taken again since)
                const uint64_t b = ticks[l.begin % kFrameTimers], e = ticks[l.end % kFrameTimers];
                run = run && b != 0 && e != 0;
                valid = valid && e >= b;
                const QueueClock *c = clock_of(l.queue);
                clocked = clocked && c != nullptr;
                if (c == nullptr)
                    continue;
                g_gpu_counts.queues[l.queue] = c->frequency;
                const double at = double(c->cpu) * qpc_ms;
                const double per_tick = 1000.0 / double(c->frequency);
                spans.emplace_back(at + double(int64_t(b - c->gpu)) * per_tick,
                                   at + double(int64_t(e - c->gpu)) * per_tick);
                // (its passes' dispatches: between its start and its end, on its queue's clock)
                for (const PassStamp &s : l.passes)
                {
                    const uint64_t pb = ticks[s.begin % kFrameTimers], pe = ticks[s.end % kFrameTimers];
                    run = run && pb != 0 && pe != 0;
                    valid = valid && pe >= pb;
                    if (s.pass >= 0 && size_t(s.pass) < perf::kPasses && pe >= pb)
                        passes[size_t(s.pass)] += double(pe - pb) * per_tick;
                }
            }
            if (g_gpu_counts.first.empty() && !lists.empty())
            {
                double lo = 0.0, hi = 0.0;
                for (size_t i = 0; i < spans.size(); ++i)
                    lo = i == 0 ? spans[i].first : std::min(lo, spans[i].first),
                    hi = i == 0 ? spans[i].second : std::max(hi, spans[i].second);
                const uint64_t b0 = ticks[lists.front().begin % kFrameTimers];
                const uint64_t e0 = ticks[lists.front().end % kFrameTimers];
                char line[320];
                snprintf(line, sizeof(line), "first frame read back: %zu lists, slots %llu..%llu of %llu taken, the first "
                         "list's ticks %llu..%llu; %s%s%s%sfrom first start to last end %.3f ms, busy %.3f ms",
                         lists.size(), (unsigned long long)lists.front().begin, (unsigned long long)lists.back().end,
                         (unsigned long long)taken, (unsigned long long)b0, (unsigned long long)e0,
                         fresh ? "" : "overwritten, ", run ? "" : "not run yet, ", valid ? "" : "an end before its start, ",
                         clocked ? "" : "no clock, ", hi - lo, perf::busy_ms(spans));
                g_gpu_counts.first = line;
            }
            const double ms = fresh && run && valid && clocked ? perf::busy_ms(std::move(spans)) : -1.0;
            uint64_t &count = !fresh ? g_gpu_counts.overwritten : !run ? g_gpu_counts.unrun
                              : !clocked ? g_gpu_counts.no_clock : ms < 0.0 || !valid ? g_gpu_counts.invalid
                              : g_gpu_counts.timed;
            count += 1;
            if (ms > 0.0)
                timed.push_back({measured_in, ms, passes});
        }
    }
    g_debug_device->unmap_buffer_region(g_frame_timer_readback);
    for (const TimedFrame &f : timed)
        g_measurement.gpu_frame(f.measured_in, f.ms, f.passes);
}

// The GPU timing's counts, for the log line at the end of a measurement.
std::string gpu_timing_counts()
{
    const std::lock_guard lock(g_frame_timer_mutex);
    const GpuTimingCounts &c = g_gpu_counts;
    std::string queues;
    for (const auto &[queue, frequency] : c.queues)
        queues += (queues.empty() ? "" : ", ") + std::to_string(frequency) + " Hz";
    return "GPU timing: " + std::to_string(g_frame_timer_next.load() - c.stamps_at_start) + " timestamps, " +
           std::to_string(c.lists) + " lists executed, " + std::to_string(c.frames_ready) + " frames read back (" +
           std::to_string(c.frames_outside) + " outside the measured parts), " + std::to_string(c.timed) + " timed, " +
           std::to_string(c.unrun) + " not run yet, " + std::to_string(c.invalid) + " invalid, " +
           std::to_string(c.overwritten) + " overwritten, " + std::to_string(c.no_clock) + " without a clock; " +
           std::to_string(c.queues.size()) + " queue(s)" + (queues.empty() ? "" : " (" + queues + ")") +
           (c.first.empty() ? "; no frame read back" : "; " + c.first);
}

void measure_performance(effect_runtime *runtime)
{
    const auto now = perf::Clock::now();
    if (const std::optional<bool> want = std::exchange(g_measure_request, std::nullopt))
    {
        g_report_asked = true;
        if (*want)
        {
            uint32_t width = 0, height = 0;
            runtime->get_screenshot_width_and_height(&width, &height);
            int effects = 0;
            if (runtime->get_effects_state())
                runtime->enumerate_techniques(nullptr, [&effects](effect_runtime *rt, effect_technique technique) {
                    effects += rt->get_technique_state(technique) ? 1 : 0;
                });
            device *const dev = runtime->get_device();
            g_report_system = perf::system_json(dev->get_api() == device_api::d3d12 ? dev->get_native() : 0,
                                                g_reshade_module, width, height, effects, g_mod_space);
            g_counting_mod_shaders = false;
            for (auto &word : g_mod_shaders_ran)
                word.store(0, std::memory_order_relaxed);
            g_mod_shader_runs = 0;
            g_measurement.start(now, g_enabled);
            event(reshade::log::level::info, "performance report: measuring (the mod on, off, on again)");
        }
        else if (const std::optional<bool> restore = g_measurement.stop())
        {
            g_enabled = *restore;
            event(reshade::log::level::info, "performance report: stopped in the EFB app");
        }
    }
    // (the mod's shaders that ran in the frame just presented go to the part it belongs to, before it ends)
    if (g_counting_mod_shaders.load(std::memory_order_relaxed))
    {
        uint32_t shaders = 0;
        for (const auto &word : g_mod_shaders_ran)
            shaders += uint32_t(std::popcount(word.load(std::memory_order_relaxed)));
        g_measurement.mod_shaders(shaders, g_mod_shader_runs.load(std::memory_order_relaxed));
    }
    if (const std::optional<bool> want = g_measurement.frame(now))
        g_enabled = *want;
    g_counting_mod_shaders = g_measurement.counts_mod_shaders();
    time_gpu_frames(g_frame.load());
    if (const std::optional<bool> restore = g_measurement.take_restore())
    {
        g_enabled = *restore;
        const perf::Result &r = g_measurement.result();
        char buf[384];
        const int n = snprintf(buf, sizeof(buf), "performance report: %.1f fps with the mod (%.1f and %.1f), %.1f "
                               "without; 99 %% of frames under %.1f ms with, %.1f ms without", r.fps_on(), r.on1.fps(),
                               r.on2.fps(), r.fps_off(), std::max(r.on1.ms_p99, r.on2.ms_p99), r.off.ms_p99);
        if (n > 0 && size_t(n) < sizeof(buf))
        {
            if (r.has_gpu())
                snprintf(buf + n, sizeof(buf) - n, "; GPU %.2f ms per frame with (%.2f and %.2f), %.2f ms without "
                         "(%u and %u frames)", r.gpu_on(), r.on1.gpu_ms(), r.on2.gpu_ms(), r.gpu_off(),
                         r.on1.gpu_frames + r.on2.gpu_frames, r.off.gpu_frames);
            else
                snprintf(buf + n, sizeof(buf) - n, "; no GPU times");
        }
        event(reshade::log::level::info, buf);
        if (r.has_gpu())
        {
            std::string passes = "performance report: GPU ms per frame by pass, with / without the mod:";
            double on = 0.0, off = 0.0;
            for (size_t k = 0; k < perf::kPasses; ++k)
            {
                char part[64];
                snprintf(part, sizeof(part), "%s %s %.3f / %.3f", k ? "," : "", perf::kPassKeys[k], r.pass_on(k),
                         r.pass_off(k));
                passes += part;
                on += r.pass_on(k);
                off += r.pass_off(k);
            }
            char rest[64];
            snprintf(rest, sizeof(rest), ", the rest %.3f / %.3f", r.gpu_on() - on, r.gpu_off() - off);
            event(reshade::log::level::info, passes + rest);
        }
        event(reshade::log::level::info, "performance report: " + std::to_string(r.mod_shaders) +
              " of the mod's shaders ran with the mod on, " + std::to_string(r.mod_shader_runs) + " times");
        event(reshade::log::level::info, "performance report: " + gpu_timing_counts());
    }
}

// The record key (developers): a recording starts, into logs/recordings/<id>, or the one running ends.
void toggle_recording(const std::string &key)
{
    if (g_recorder.recording())
    {
        g_recorder.stop("the key again (" + key + ")");
        return;
    }
    const uint32_t id = next_capture_id();
    const fs::path dir = g_data_dir / "logs" / "recordings" / std::to_string(id);
    const float c46 = g_cloud_fill_setting.load(std::memory_order_relaxed);
    const uint32_t fill = g_cloud_fill.load(std::memory_order_relaxed);
    char c46_text[32];
    snprintf(c46_text, sizeof(c46_text), "%g", c46);
    const std::string context = std::string("mod = ") + (g_enabled.load() ? "on" : "off (stock shaders)") +
                                "\nC46 = " + c46_text + " (the fill-in: " +
                                (fill & kCloudFillBit ? "on" : "off") + (fill & kCloudFillViewBit ? ", the view" : "") +
                                ")\nkey = " + key + '\n';
    std::string why;
    const recorder::Log log = [](bool warning, const std::string &message) {
        event(warning ? reshade::log::level::warning : reshade::log::level::info, message);
    };
    if (g_recorder.start(dir, id, context, log, why))
        event(reshade::log::level::info,
              "recording " + std::to_string(id) + " started (" + key + "): up to " +
                  std::to_string(recorder::kMaxFrames) + " presents or " +
                  std::to_string(int(recorder::kSeconds)) + " s, the key again ends it sooner");
    else
        event(reshade::log::level::warning, "recording " + std::to_string(id) + " not started: " + why);
}

// The mod's hotkeys this frame: which actions' keys were pressed, exactly with their modifiers. While the app
// learns a key, none fire, and the keys pressed go to the learner (hotkeys.h).
std::array<bool, hotkeys::kActions> poll_hotkeys(effect_runtime *runtime)
{
    std::array<bool, hotkeys::kActions> fired = {};
    const bool ctrl = runtime->is_key_down(VK_CONTROL), shift = runtime->is_key_down(VK_SHIFT),
               alt = runtime->is_key_down(VK_MENU);
    if (const int action = g_hotkey_learner.action(); action >= 0)
    {
        hotkeys::Press press;
        press.ctrl = ctrl;
        press.shift = shift;
        press.alt = alt;
        press.escape = runtime->is_key_pressed(VK_ESCAPE);
        press.backspace = runtime->is_key_pressed(VK_BACK);
        for (const uint8_t vk : hotkeys::learnable())
            if (runtime->is_key_pressed(vk))
            {
                press.vk = vk;
                break;
            }
        if (g_hotkey_learner.step(g_hotkeys, press, seconds_now()))
            save_hotkeys(std::string("learned for ") + hotkeys::kNames[action]);
        return fired;
    }
    for (int a = 0; a < hotkeys::kActions; ++a)
    {
        const hotkeys::Key &k = g_hotkeys[a];
        fired[a] = !k.none() && k.ctrl == ctrl && k.shift == shift && k.alt == alt && runtime->is_key_pressed(k.vk) &&
                   (g_developer || !hotkeys::kDeveloperOnly[a]);
    }
    return fired;
}

void on_present(effect_runtime *runtime)
{
    const uint64_t frame = ++g_frame;
    if (g_set_stale.load(std::memory_order_relaxed) && !g_set_busy.load(std::memory_order_acquire))
        make_set_pipelines();
    // (once the GPU has run the logged frames: their GPU times)
    if (const uint64_t first = g_draw_log_frame.load();
        first != UINT64_MAX && frame == first + kDrawLogFrames + kGpuTimerDelayFrames)
        write_draw_log();
    // (once per game device: again if the game ever recreates its device)
    static device *debug_tried = nullptr;
    if (g_debug_device == nullptr && runtime->get_device() != debug_tried)
    {
        debug_tried = runtime->get_device();
        create_debug_resources(debug_tried);
    }
    const int learning = g_hotkey_learner.action();
    const std::string note = g_hotkey_learner.note();
    const std::array<bool, hotkeys::kActions> keys = poll_hotkeys(runtime);
    const auto key_name = [](int action) { return hotkeys::text(g_hotkeys[action]); };
    if (keys[hotkeys::kToggle])
    {
        if (g_measurement.running())
        {
            g_measurement.stop();
            event(reshade::log::level::info, "performance report: stopped (" + key_name(hotkeys::kToggle) + ")");
        }
        g_enabled = !g_enabled;
        event(reshade::log::level::info, g_enabled ? "replacements ON" : "replacements OFF (stock shaders)");
    }
    if (keys[hotkeys::kCloudFog])
        set_cloud_fog_off(!g_cloud_fog_off.load(std::memory_order_relaxed), key_name(hotkeys::kCloudFog));
    if (keys[hotkeys::kPause])
    {
        event(reshade::log::level::info, std::string("the sim's full pause ") + (weather::sim_paused() ? "off" : "on") +
                                             " (" + key_name(hotkeys::kPause) + ")");
        weather::toggle_pause();
    }
    // (the EFB app's unsaved changes go to tunables.ini before the reload reads it; the state goes out at once
    // when a hotkey changed what it shows)
    const bool shown = keys[hotkeys::kToggle] || keys[hotkeys::kCloudFog] ||
                       learning != g_hotkey_learner.action() || note != g_hotkey_learner.note();
    if (keys[hotkeys::kReload])
        g_reload_due = true;
    if (shown)
        g_publish_due = true;
    // (another window's thread is at it: not waited for, the next frame's sync takes the rest)
    if (const std::unique_lock lock(g_settings_mutex, std::try_to_lock); lock.owns_lock())
    {
        const bool reload_key = g_reload_due.exchange(false), publish = g_publish_due.exchange(false);
        if (sync_settings(reload_key, runtime->get_hwnd(), publish))
        {
            reload(runtime->get_device());
            if (!g_unsaved.empty())  // (they couldn't be saved: the file the reload read lacks them)
                apply_changes(g_unsaved.changes());
        }
    }
    measure_performance(runtime);
    if (keys[hotkeys::kCapture] || g_auto_capture_due.exchange(false))
        request_capture(frame);
    if (keys[hotkeys::kGpuTimes])
        request_gpu_times(frame);
    if (keys[hotkeys::kRecord])
        toggle_recording(key_name(hotkeys::kRecord));
    g_recorder.present(runtime, frame, g_rendered_frames.load(std::memory_order_relaxed));
    advance_capture(runtime, frame);
    if (frame % kDispatchRateFrames == 0)
        log_dispatch_rates(frame);
    collect_garbage(frame);
    update_effective_tunables();
    write_cloud_settings();
    upload_anchor_table(runtime, frame);
    read_fog_for_lights(runtime, frame);
    update_light_steps(frame);
    upload_aureole_settings(runtime, frame);
    {
        // (developers: what the glow's steps cost this thread, a line a minute in events.log)
        static double worst = 0.0, sum = 0.0;
        static int reads = 0, builds = 0;
        static auto told = std::chrono::steady_clock::now();
        const GlowState::Step before = g_glow.step;
        const auto t0 = std::chrono::steady_clock::now();
        advance_ground_glow(runtime, frame);
        const auto t1 = std::chrono::steady_clock::now();
        const double ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
        worst = std::max(worst, ms);
        sum += ms;
        reads += before == GlowState::Step::copied && g_glow.step != before;
        builds += before == GlowState::Step::building && g_glow.step != before;
        if (std::chrono::duration<double>(t1 - told).count() >= 60.0)
        {
            if (reads > 0 && g_developer)
            {
                char line[200];
                snprintf(line, sizeof(line), "ground glow: this minute %d reads, %d finished on the build thread; the "
                         "present thread %.1f ms in all, %.2f ms its worst frame", reads, builds, sum, worst);
                event(reshade::log::level::info, line);
            }
            worst = sum = 0.0;
            reads = builds = 0;
            told = t1;
        }
    }
    if (g_developer)
        advance_ab(frame, runtime->get_hwnd());
}

void open_logs()
{
    const fs::path dir = g_data_dir / "logs";
    std::error_code ec;
    fs::create_directories(dir, ec);
    g_pipeline_log.open(dir / "pipelines.tsv", std::ios::trunc);
    g_pipeline_log << "crc32\tstage\tentry\tlayout\n";
    g_dispatch_log.open(dir / "dispatches.tsv", std::ios::trunc);
    g_dispatch_log << "crc32\tentry\tgroups_x\tgroups_y\tgroups_z\n";
    g_layout_log.open(dir / "layouts.txt", std::ios::trunc);
    g_event_log.open(dir / "events.log", std::ios::trunc);
    g_rootsig_log.open(dir / "rootsigs.log", std::ios::trunc);
    g_create_log.open(dir / "compute_creates.tsv", std::ios::trunc);
    g_create_log << "crc32\tlayout\n";
    g_texture_log.open(dir / "textures3d.tsv", std::ios::trunc);
    g_texture_log << "width\theight\tdepth\tlevels\tdxgi_format\tusage\theap\n";
    g_graphics_log.open(dir / "graphics.tsv", std::ios::trunc);
    g_graphics_log << "pixel shader crc32\tentry\tpipeline\trender targets (DXGI formats)\tdepth\tRT0 blending\tRT1 blending\n";
    g_rate_log.open(dir / "dispatch_rates.log", std::ios::trunc);
}
} // namespace

extern "C" __declspec(dllexport) bool AddonInit(HMODULE addon_module, HMODULE reshade_module)
{
    if (!reshade::register_addon(addon_module, reshade_module))
        return false;

    g_data_dir = resolve_data_dir(addon_module);
    g_reshade_module = reshade_module;
    reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "InjectRootSignature", g_inject);
    reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "InjectGraphicsRootSignature", g_inject_graphics);
    reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "RegisterSpace", g_mod_space);
    reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "Developer", g_developer);
    // (the automatic captures only for developers: each is ~13.5 MB, one per sim start, and nothing removes them)
    g_auto_capture = g_developer;
    g_auto_capture_radar = g_developer;
    open_logs();
    if (g_developer)
        event(reshade::log::level::info, "developer install (ReShade.ini Developer=1): the pause hotkey, the weather "
                                         "holds in any pause, and a capture at the first replaced dispatch");
    if (g_mod_space != 50)
        event(reshade::log::level::info, "root parameters in register space " + std::to_string(g_mod_space) + " (installed with --renodx)");
    // Settings and presets from before Cloud density (settings_bridge.h cloud_density_from), before anything reads them
    {
        const bool mine = settings::presets::carry_over(tunables_path());
        const size_t presets = settings::presets::carry_over_all(presets_dir());
        if (mine || presets)
            event(reshade::log::level::info, std::string("Cloud density carried over from Solid clouds (0 where it was "
                                                         "the sim's, else the default): ") +
                  (mine ? "the settings" : "") + (mine && presets ? " and " : "") +
                  (presets ? std::to_string(presets) + " preset(s)" : ""));
    }
    load_names();
    g_replacements = load_replacements(g_lazy_replacements);
    g_set_files = load_set_files();
    if (g_developer)
        g_glow_lattice_code = read_file(glow_lattice_file());
    g_lamp_shadow_code = read_file(lamp_shadow_file());
    if (g_lamp_shadow_code.empty())
        event(reshade::log::level::warning, "no " + lamp_shadow_file().filename().string() +
              ": the aircraft lights in cloud can't see the airframe, they stay the sim's own");
    g_tunables = load_tunables();
    g_ozone_setting = load_tunables<kTunableCount + 1>()[kTunableCount];  // T14
    weather::set_haze_field(load_tunable('T', 15, 1.0f) > 0.0f);
    weather::set_haze_strength(load_tunable('T', 16, 1.0f));
    weather::set_ground_clear(load_tunable('C', 48, float(anchor::kGroundClearM)));  // (developers: the density's clearance)
    // (the airport glow and the lights' aureoles: in the release from 18 Dec, at the values the user tested with)
    g_glow_strength.store(std::max(load_tunable('C', 49, 2.5f), 0.0f), std::memory_order_relaxed);
    g_glow_lamps.store(std::max(load_tunable('C', 53, 2.5f), 0.0f), std::memory_order_relaxed);
    g_glow_lattice.store(load_tunable('C', 54, 1.0f) != 0.0f, std::memory_order_relaxed);
    g_fog_resolved.store(load_tunable('C', 56, 1.0f) != 0.0f, std::memory_order_relaxed);
    g_aureole_strength.store(std::max(load_tunable('C', 50, 1.0f), 0.0f), std::memory_order_relaxed);
    g_aureole_width.store(std::clamp(load_tunable('C', 51, 1.0f), 0.1f, 20.0f), std::memory_order_relaxed);
    g_aureole_reach.store(std::clamp(load_tunable('C', 52, 12.0f), 0.0f, 20.0f), std::memory_order_relaxed);
    for (int c = 0; c < glow_map::kClasses; ++c)
        g_light_levels[c].store(std::clamp(load_tunable('C', 57 + c, 1.0f), 0.01f, 100.0f), std::memory_order_relaxed);
    g_light_mode.store(std::clamp(int(std::lround(load_tunable('C', 60, 0.0f))), 0, 6), std::memory_order_relaxed);
    g_light_fog.store(load_tunable('C', kLightFogKey, 1.0f) > 0.0f, std::memory_order_relaxed);
    g_light_step_factor.store(std::clamp(load_tunable('C', 61, 2.236f), 1.0f, 5.0f), std::memory_order_relaxed);
    g_light_day_boost.store(std::clamp(load_tunable('C', 63, 5.0f), 1.0f, 25.0f), std::memory_order_relaxed);
    g_light_step_ref.store(std::clamp(load_tunable('C', 62, 3.0f), 1.0f, 5.0f), std::memory_order_relaxed);
    g_cloud_tilt_view.store(load_tunable('T', 17, 0.0f) > 0.0f, std::memory_order_relaxed);
    g_cloud_plane_light.store(std::clamp(load_tunable('C', 36, 0.0f), 0.0f, 1.0f), std::memory_order_relaxed);
    g_cloud_tops.store(std::clamp(int(load_tunable('C', 37, 2.0f)), 0, 2), std::memory_order_relaxed);
    g_own_lights_setting.store(load_tunable('C', kOwnLightsKey, 1.0f), std::memory_order_relaxed);  // (lights in cloud)
    g_own_lights.store(own_lights_bits(load_tunable('C', kOwnLightsKey, 1.0f), load_tunable('C', 0, 1.0f)),
                       std::memory_order_relaxed);
    g_lamp_beam.store(std::clamp(load_tunable('C', 41, 4.0f), 1.0f, 20.0f), std::memory_order_relaxed);  // (their beams)
    g_lamp_glow.store(std::clamp(load_tunable('C', 42, 1.0f), 0.0f, 100.0f), std::memory_order_relaxed);  // (their glow)
    g_lamp_tex.store(std::clamp(load_tunable('C', 44, 0.7f), 0.0f, 2.0f), std::memory_order_relaxed);  // (the wisps)
    g_cloud_ambient.store(std::clamp(load_tunable('C', 43, 1.0f), 0.0f, 4.0f), std::memory_order_relaxed);  // (sky light)
    g_solid_edge.store(std::clamp(load_tunable('C', 45, 150.0f), 0.0f, 4000.0f), std::memory_order_relaxed);  // (edges)
    g_cloud_fill_setting.store(load_tunable('C', 46, 1.0f), std::memory_order_relaxed);  // (the fill-in)
    g_cloud_density.store(std::clamp(load_tunable('C', kCloudDensityKey, 1.0f), 0.0f, kCloudDensityMax),
                          std::memory_order_relaxed);  // (the clouds' density)
    g_cloud_fill.store(cloud_fill_bits(load_tunable('C', 46, 1.0f), load_tunable('C', 0, 1.0f)),
                       std::memory_order_relaxed);
    g_old_fog.store(load_tunable('C', 40, 0.0f) > 0.0f, std::memory_order_relaxed);     // (the earlier in-cloud fog)
    g_fog_field_off.store(load_tunable('C', 40, 0.0f) < 0.0f, std::memory_order_relaxed);  // (... or without its field)
    g_effective_tunables = g_tunables;
    g_radar_tunables = load_tunables('R');
    g_cloud_tunables = load_tunables<kCloudTunableCount>('C');
    g_hotkeys = hotkeys::load(hotkeys_path());
    if (std::error_code ec; fs::exists(hotkeys_path(), ec))
        event(reshade::log::level::info, "hotkeys: " + hotkeys_summary() + " (" + hotkeys_path().string() + ")");
    bool weather_feed = true;
    reshade::get_config_value(nullptr, "ATMOSPHEREMOD", "WeatherFeed", weather_feed);
    if (weather_feed)
        weather::start(g_data_dir / "logs", g_developer);

    reshade::register_event<reshade::addon_event::destroy_device>(on_destroy_device);
    reshade::register_event<reshade::addon_event::init_command_list>(on_init_command_list);
    reshade::register_event<reshade::addon_event::destroy_command_list>(on_destroy_command_list);
    reshade::register_event<reshade::addon_event::reset_command_list>(on_reset_command_list);
    reshade::register_event<reshade::addon_event::close_command_list>(on_close_command_list);
    reshade::register_event<reshade::addon_event::create_pipeline_layout>(on_create_pipeline_layout);
    reshade::register_event<reshade::addon_event::init_pipeline_layout>(on_init_pipeline_layout);
    reshade::register_event<reshade::addon_event::destroy_pipeline_layout>(on_destroy_pipeline_layout);
    reshade::register_event<reshade::addon_event::create_pipeline>(on_create_pipeline);
    reshade::register_event<reshade::addon_event::init_pipeline>(on_init_pipeline);
    reshade::register_event<reshade::addon_event::destroy_pipeline>(on_destroy_pipeline);
    reshade::register_event<reshade::addon_event::init_resource>(on_init_resource);
    reshade::register_event<reshade::addon_event::bind_pipeline>(on_bind_pipeline);
    reshade::register_event<reshade::addon_event::bind_viewports>(on_bind_viewports);
    reshade::register_event<reshade::addon_event::dispatch>(on_dispatch);
    reshade::register_event<reshade::addon_event::build_acceleration_structure>(on_build_acceleration_structure);
    reshade::register_event<reshade::addon_event::dispatch_rays>(on_dispatch_rays);
    reshade::register_event<reshade::addon_event::draw>(on_draw);
    reshade::register_event<reshade::addon_event::draw_indexed>(on_draw_indexed);
    reshade::register_event<reshade::addon_event::draw_or_dispatch_indirect>(on_draw_or_dispatch_indirect);
    reshade::register_event<reshade::addon_event::execute_command_list>(on_execute_command_list);
    // (the performance report's GPU time: a list's start, at its first command; see on_reset_command_list)
    reshade::register_event<reshade::addon_event::barrier>(start_frame_timing_void);
    reshade::register_event<reshade::addon_event::bind_render_targets_and_depth_stencil>(start_frame_timing_void);
    reshade::register_event<reshade::addon_event::begin_render_pass>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::clear_depth_stencil_view>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::clear_render_target_view>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::clear_unordered_access_view_uint>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::clear_unordered_access_view_float>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::copy_resource>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::copy_buffer_region>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::copy_buffer_to_texture>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::copy_texture_region>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::copy_texture_to_buffer>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::resolve_texture_region>(start_frame_timing_bool);
    reshade::register_event<reshade::addon_event::reshade_present>(on_present);

    event(reshade::log::level::info, "data dir " + g_data_dir.string() + ", " + std::to_string(g_names.size()) +
          " shader names, " + std::to_string(g_replacements.size()) + " replacement(s), root signature injection " +
          (g_inject ? "on" : "off") + " (graphics " + (g_inject_graphics ? "on" : "off") + ")");
    return true;
}

extern "C" __declspec(dllexport) void AddonUninit(HMODULE addon_module, HMODULE reshade_module)
{
    weather::stop();
    join_set_thread();
    screen_shot::join();
    g_recorder.join();
    reshade::unregister_addon(addon_module, reshade_module);
}
