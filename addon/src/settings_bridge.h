// Settings from the EFB app: the AtmosphereMod EFB app shows the main tunables
// as switches and value bars (efb/PackageSources/AtmoWeather/src/specs.ts, its
// UI in src/ui) and
// talks to the add-on over CommBus, through the weather feed's SimConnect
// connection (weather_feed.cpp):
//
//   AtmosphereMod.Settings  app -> add-on  {"get":true}, {"set":{"T3":4.5,"C2":0.4}}, {"enabled":false},
//                                          {"reload":true} (as Ctrl+Shift+F10), {"savePreset":"name"},
//                                          {"loadPreset":"name"} (+ "discard":true, "fill":"defaults"|"current"),
//                                          {"deletePreset":"name"}, {"importPreset":true} (a file dialog:
//                                          file_dialog.h), {"measure":true|false} (the performance
//                                          report's measurement: perf_report.h), {"learnHotkey":"cloudFog"}
//                                          (the next keys pressed become its hotkey; "" stops),
//                                          {"setHotkey":{"toggle":"Ctrl+Shift+F9","cloudFog":""}} (hotkeys.h),
//                                          {"cloudFogOff":true|false} (the in-cloud fog, as its hotkey)
//   AtmosphereMod.State     add-on -> app  {"enabled":true,"T":[...],"C":[...],"TE":[...],"weather":"...",
//                                          "metarSource":"Active Sky","version":"0.5.1","presets":["Default",...],"preset":"name",
//                                          "presetSaved":true,"presetsMissing":{"name":["C34",...]},
//                                          "presetNote":"...","report":{...},"hotkeys":{"toggle":"...",...},
//                                          "learning":"cloudFog","hotkeyNote":"set:cloudFog",
//                                          "cloudFogOff":false,"otherHotkeys":[{"addon","what","keys"},...]}
//
// T and C are tunables.ini's values, TE the atmosphere tunables the shaders
// get (with the METAR's haze blended in by T13), enabled the Ctrl+Shift+F9
// switch, version the add-on's (addon/CMakeLists.txt), presets the saved sets
// of tunables (namespace presets below), preset and presetSaved the one the
// settings are (presets::current), presetsMissing the settings presets lack
// (presets::missing: the app asks what to do about them before loading one)
// and presetNote why the last preset request
// failed, or what an import did ("" if there's nothing to say). The present
// thread applies the changes
// (atmosphere_mod.cpp) and saves them into tunables.ini once they have rested
// for a second.

#pragma once

#include <chrono>
#include <filesystem>
#include <functional>
#include <map>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace settings
{
constexpr const char *kSettingsEvent = "AtmosphereMod.Settings";
constexpr const char *kStateEvent = "AtmosphereMod.State";

// One tunable: T3, C20, ...
struct Change
{
    char prefix = 'T';
    unsigned index = 0;
    float value = 0.0f;
};

// What a load does about the settings the preset lacks (those Default has):
// leaves them as they are, or first fills them into the preset, with Default's
// values or the current ones (tunables.ini's).
enum class Fill
{
    none,
    defaults,
    current,
};

struct Requests
{
    std::vector<Change> set;      // in the order asked for
    std::optional<bool> enabled;  // the Ctrl+Shift+F9 switch
    bool reload = false;          // as Ctrl+Shift+F10
    // a preset's name as the app sent it (presets:: checks it); the last one of each
    std::optional<std::string> save_preset, load_preset, delete_preset;
    bool discard = false;     // load_preset may replace settings no preset has (the user said so)
    Fill fill = Fill::none;  // load_preset: the settings it lacks
    bool import_preset = false;  // a file to choose and add as a preset
    std::optional<bool> measure;  // the performance report: start (true) or stop (false) a measurement
    std::optional<std::string> learn_hotkey;  // an action's name (hotkeys.h): learn its keys; "": stop learning
    std::vector<std::pair<std::string, std::string>> set_hotkeys;  // (action, keys as text; "" for none), in order
    std::optional<bool> cloud_fog_off;  // the in-cloud fog off for now (true) or on again
    // Community Presets: a preset's look wanted for sharing (its name), and a shared preset to add (name, values)
    std::optional<std::string> export_preset;
    std::optional<std::pair<std::string, std::vector<Change>>> add_preset;
};

// A message from the app (the weather feed's thread). Unreadable parts are
// ignored. Any thread.
void on_message(const std::string &json);

// Present thread: what the app asked for since the last call.
Requests take();

// Present thread: the state the app shows. It is sent when it changes, or when
// the app asks for it (it starts, or its view opens).
void publish(std::string state_json);

// Weather feed's thread: the state to send now, if any.
std::optional<std::string> to_send();

// Writes the values into the tunables file in place: the value on each of
// their lines is replaced, comments and order kept; keys the file lacks are
// appended. Written to a temporary file first, then moved over the original.
// False if it couldn't, with the file as it was: also if it's there but can't
// be read (it would be left with these values alone).
bool save(const std::filesystem::path &file, const std::vector<Change> &values);

// The changes that are applied but not yet in tunables.ini: written once they
// have rested for a second, kept and tried again when that fails. One thread at
// a time (atmosphere_mod.cpp g_settings_mutex).
class Unsaved
{
public:
    using Clock = std::chrono::steady_clock;
    static constexpr std::chrono::seconds kRest{1}, kRetry{5};

    // One per key, the last value asked for.
    void add(const Change &change, Clock::time_point now);
    bool due(Clock::time_point now) const { return !changes_.empty() && now >= due_; }
    // Into the file, due or not. False if it failed: the changes stay.
    bool save(const std::filesystem::path &file, Clock::time_point now);
    bool empty() const { return changes_.empty(); }
    const std::vector<Change> &changes() const { return changes_; }
    // Failed saves since the last that worked (the log has the first alone).
    unsigned failures() const { return failures_; }

private:
    std::vector<Change> changes_;
    Clock::time_point due_{};
    unsigned failures_ = 0;
};

// A value as the file and the app get it: the shortest text that reads back
// as the same float.
std::string format(float value);

// Presets: saved sets of tunables, <name>.ini in a folder (the add-on's
// <data>/presets), each a copy of tunables.ini. "Default" holds the shipping
// defaults (the installer writes it at every install): the app can load it,
// never overwrite or delete it. The settings are a preset's while tunables.ini
// has exactly its values (current); a load replaces settings that no preset has
// only when the app says to discard them. The preset saved or loaded last is
// kept in the folder's last.txt (with, after a load, a hash of the settings it
// left). Names: ASCII letters, digits, space and
// - _ ( ) . , + ', 1 to kNameMax characters, not a Windows device name: the
// file can't leave the folder.
// Cloud density (C47) for settings from before it (up to 0.9.0), which have Solid clouds (C16, 0..4, 0 the sim's)
// and Visibility inside clouds (C33) in its place. No old value looks like a new one (Solid clouds made the whole
// cloud denser, on a far weaker scale; Cloud density is the outer shell's thickness, real inside), so: Solid clouds
// at the sim's becomes 0 (the sim's look from outside, the softest), anything else the default, real clouds.
constexpr unsigned kSolidCloudsIndex = 16, kCloudDensityIndex = 47;
constexpr float kCloudDensityDefault = 1.0f;
inline float cloud_density_from(float solid_clouds) { return solid_clouds > 0.0f ? kCloudDensityDefault : 0.0f; }

namespace presets
{
// A tunables file or a preset that has Solid clouds but no Cloud density gets its Cloud density line
// (cloud_density_from), once: true if it was written. Other files are left alone.
bool carry_over(const std::filesystem::path &file);

// carry_over for every preset in the folder: how many it wrote.
size_t carry_over_all(const std::filesystem::path &dir);

constexpr const char *kDefault = "Default";
constexpr size_t kNameMax = 40;

// The name trimmed, or "" if it isn't one a preset may have.
std::string valid_name(const std::string &name);

// The presets in the folder: Default first, then by name.
std::vector<std::string> list(const std::filesystem::path &dir);

// What list and current depend on: the folder's files and tunables.ini, with
// their sizes and write times (cheap: nothing is read).
std::string stamp(const std::filesystem::path &dir, const std::filesystem::path &tunables);

struct Current
{
    std::string name;    // "" while no preset has the settings and none was saved or loaded
    bool saved = false;  // tunables.ini has exactly the preset's values
};

// The preset the settings are. First the one saved or loaded last (while it's
// there), if it has exactly tunables.ini's values (the keys `known` accepts,
// finite) or the settings are as its load left them (a preset without some
// settings, from an older version or a public install, never has exactly
// tunables.ini's). Else another with exactly tunables.ini's values; else the
// last one, not saved (the settings changed since).
Current current(const std::filesystem::path &dir, const std::filesystem::path &tunables,
                const std::function<bool(char prefix, unsigned index)> &known);

// tunables.ini (as it is on disk) saved as preset `name` (replacing one of that
// name), not Default. False with `error` on failure.
bool save(const std::filesystem::path &dir, const std::string &name, const std::filesystem::path &tunables,
          std::string &error);

// For each preset but Default, the settings Default has (`known` keys) and it
// doesn't: "C34", ... (it's from an older version, or they were left out).
// Presets that lack none aren't in it.
std::map<std::string, std::vector<std::string>> missing(const std::filesystem::path &dir,
                                                        const std::function<bool(char prefix, unsigned index)> &known);

// Preset `name`'s values written into tunables.ini, in place (comments and
// order kept): only keys `known` accepts, with finite values, and only if the
// preset has at least one. The settings it lacks (that Default has) stay as
// they are, or are first added to the preset (`fill`: Default's values or the
// current ones), so it has them from then on. Unless `discard`, only while a
// preset has the settings (current is saved): settings that no preset has are
// never replaced unasked. Returns how many values the preset has, 0 with
// `error` when tunables.ini wasn't changed.
size_t load(const std::filesystem::path &dir, const std::string &name, const std::filesystem::path &tunables,
            const std::function<bool(char prefix, unsigned index)> &known, bool discard, Fill fill,
            std::string &error);

// Preset `name` deleted (not Default). False with `error` on failure.
bool remove(const std::filesystem::path &dir, const std::string &name, std::string &error);

// The file `from` (one somebody shared, say) added as a new preset, named after
// the file: what a preset's name can't have becomes spaces ("Imported" if
// nothing is left), and " (2)", " (3)" ... are added while a preset has that
// name (or it's Default): no preset is replaced. Only a file with settings in
// it (`known` keys), up to kImportMax bytes, from outside the folder; a UTF-8
// byte-order mark is dropped. Returns the preset's name, "" with `error` on
// failure.
constexpr size_t kImportMax = 1 << 20;
std::string import(const std::filesystem::path &dir, const std::filesystem::path &from,
                   const std::function<bool(char prefix, unsigned index)> &known, std::string &error);

// Community Presets (the EFB app's shared presets): what a shared preset is, the look only. A T or C key `known`
// accepts, not C13-C15 (the aircraft's, set by the add-on); never R (the weather radar's: the user's own).
bool shareable(char prefix, unsigned index, const std::function<bool(char prefix, unsigned index)> &known);

// Preset `name`'s look, for sharing: its shareable values, in key order. Empty with `error` if there's no such
// preset or nothing to share in it.
std::vector<Change> look(const std::filesystem::path &dir, const std::string &name,
                         const std::function<bool(char prefix, unsigned index)> &known, std::string &error);

// A shared preset added as a new preset: Default's file (else tunables.ini's) with the shared values written in
// (only shareable ones), and the radar's R values from tunables.ini (the user's own). Settings it lacks keep
// Default's values: it's complete, so loading it asks nothing. Named `name` ("Shared" if it can't be one), with
// " (2)", " (3)" ... while a preset has that name: none is replaced. Returns the name, "" with `error`.
std::string add_shared(const std::filesystem::path &dir, const std::string &name, const std::vector<Change> &values,
                       const std::filesystem::path &tunables,
                       const std::function<bool(char prefix, unsigned index)> &known, std::string &error);
} // namespace presets
} // namespace settings
