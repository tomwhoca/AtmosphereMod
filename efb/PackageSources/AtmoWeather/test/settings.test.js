// Checks the EFB app's logic without the sim: bundles the modules the UI uses (test/entry.ts: no SDK, no DOM at
// load) for Node, then tests the friendly units against the shipping defaults, the store's messages to the add-on
// (with a stand-in host), presets, What's new, the performance report (against the sheet's script, in a stand-in
// for Apps Script), hotkeys, the METAR in words and the update check. Run by tools/test_efb_settings.py.

const esbuild = require("esbuild");
const path = require("path");
const os = require("os");
const fs = require("fs");
const vm = require("vm");

const out = path.join(os.tmpdir(), "atmo-app-test.js");
esbuild.buildSync({
  entryPoints: [path.join(__dirname, "entry.ts")],
  bundle: true,
  platform: "node",
  format: "cjs",
  outfile: out,
  logLevel: "error",
});
global.window = { setTimeout, clearTimeout };
const app = require(out);
const { TABS } = app.specs;
const { DEFAULTS } = app.defaults;
const { PRESET_DEFAULT, presetChar, presetName, sameName, missingText } = app.presets;
const { WHATS_NEW, PREVIOUS, whatsNewDue, closedValue } = app.whatsnew;
const perf = app.report;
const hk = app.hotkeys;
const { Store } = app.model;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** A host for the store (src/ui/host.ts): what it sends, and the add-on's state on request. */
function fakeHost() {
  const sent = [];
  let tell = () => undefined;
  return {
    sent,
    state: (s) => tell(JSON.parse(JSON.stringify(s))),
    host: {
      version: "test",
      send: (d) => sent.push(JSON.parse(JSON.stringify(d))),
      onState: (cb) => { tell = cb; return () => undefined; },
      onMetar: (cb) => { cb(""); return () => undefined; },
      onLinkStatus: (cb) => { cb(""); return () => undefined; },
      onPanel: (cb) => { cb({ width: 0, height: 0, vertical: true, size: 0 }); return () => undefined; },
      simvar: () => 0,
      openUrl: () => undefined,
      textFocus: () => undefined,
      load: () => undefined,
      save: () => undefined,
    },
  };
}

let failures = 0;
function check(ok, what) {
  console.log(`${ok ? "ok  " : "FAIL"} ${what}`);
  if (!ok) failures++;
}

// friendly units: each default shows inside its slider's range and converts back
for (const tab of TABS) {
  for (const s of tab.settings) {
    check(DEFAULTS[s.key] !== undefined, `${s.key} (${s.label}) has a shipping default`);
    if (s.kind !== "slider") {
      continue;
    }
    const raw = DEFAULTS[s.key];
    const d = s.toDisplay(raw);
    const back = s.toRaw(d);
    check(d >= s.min - 1e-9 && d <= s.max + 1e-9, `${s.key}: default ${raw} shows as ${s.format(d)}, inside ${s.min}..${s.max}`);
    check(Math.abs(back - raw) <= 1e-6 * Math.max(1, Math.abs(raw)), `${s.key}: ${s.format(d)} converts back to ${back}`);
    for (const end of [s.min, s.max]) {
      check(Number.isFinite(s.toRaw(end)) && s.toRaw(end) >= 0, `${s.key}: the slider's end ${s.format(end)} is ${s.toRaw(end)}`);
    }
  }
}
const spec = (key) => TABS.flatMap((t) => t.settings).find((s) => s.key === key);
check(spec("C1").format(spec("C1").toDisplay(0.95)) === "2.2°", "silver lining: g 0.95 is 2.2°");
check(Math.abs(spec("C10").toRaw(4.8) - 5) < 1e-9, "glory ring 4.8° is a 5 um droplet");
check(spec("C17").format(spec("C17").toDisplay(0)) === "the sim's", "bases: C17 = 0 (the sim's profile) shows as the sim's");
check(spec("C5").format(spec("C5").toDisplay(0)) === "×1.0", "deep light: C5 = 0 (the sim's) shows as ×1.0");
check(spec("T10").format(1.3) === "1.3 continental blue" && spec("T10").format(0.2) === "0.2 humid white", "haze colour names");
check(spec("C9").format(0) === "off" && spec("C47").format(0) === "0 %", "off at 0; cloud density 0 % (the softest)");
check(spec("C47").format(spec("C47").toDisplay(1)) === "real" && spec("C47").format(spec("C47").toDisplay(1.5)) === "150 %"
      && spec("C47").max === 300, "cloud density: 1 is real, in per cent up to 300");
check(spec("T3").manualHaze && spec("T10").manualHaze && !spec("T9").manualHaze, "manual haze: T3..T10 but not the glare");
check(["C17", "C19", "C34", "C45"].every((k) => spec(k).needs === "C0"),
      "cloud bases, high-cloud thickness, structure and soft edges work at every cloud density (0 % too)");
check(!spec("C16") && !spec("C33") && !spec("C24"), "Solid clouds, Visibility inside clouds and the types' thicknesses retired");
check(spec("T16").metarOnly && !spec("T3").metarOnly && spec("T16").toDisplay(1) === 100 && spec("T16").toRaw(50) === 0.5 &&
      spec("T16").min === 0 && spec("T16").max === 200 && spec("T16").format(100) === "100 %",
      "haze strength: 100 % is as reported, 0-200 %, only with the METAR's haze");
// descriptions: "In reality", then "This setting" (and an experimental one's note); only "This setting" for the
// settings not modelled on the real world (tipPanel heads them by the count)
for (const s of TABS.flatMap((t) => t.settings)) {
  const want = (s.reality === false ? 1 : 2) + (s.experimental ? 1 : 0);
  check(s.tip.split("\n").length === want, `${s.key}: its description in ${want} part(s)`);
}
check(["C46", "T16", "C21"].every((k) => spec(k).reality === false)
      && TABS.flatMap((t) => t.settings).filter((s) => s.reality === false).length === 3,
      "no \"In reality\" for Fix pixelated clouds issue, Haze strength and Station radius only");
check(spec("C39").kind === "switch" && spec("C39").needs === "C0" && spec("C39").rayTracing && spec("C39").notInPresets
      && DEFAULTS.C39 === 1 && app.specs.NOT_IN_PRESETS.join() === "C39,C64,C60",
      "Aircraft lights in cloud: off by default, needs Mod Clouds and the sim's ray tracing, kept out of presets");

{
  const c = spec("C60");
  check(c.kind === "choice" && c.notInPresets && c.options.map((o) => `${o.value}:${o.label}`).join()
        === "0:MSFS default,1:Automatic,2:1,3:2,4:3,5:4,6:5" && DEFAULTS.C60 === 1
        && app.specs.choiceText(c, 1) === "Automatic" && app.specs.choiceText(c, 0) === "MSFS default"
        && app.specs.choiceText(c, 6) === "5",
        "Airport light brightness: the sim's own, automatic (the default) or a step of 1 to 5, kept out of presets");
}

check(spec("C64").kind === "switch" && spec("C64").notInPresets && DEFAULTS.C64 === 1
      && TABS.find((t) => t.name === "Airport Lights").settings.map((s) => s.key).join() === "C64,C60",
      "Airport lights in fog: a switch, on by default, kept out of presets, before the brightness");

(async () => {
  // the store (src/ui/model.ts): the add-on's state, and the messages to it
  const f = fakeHost();
  const store = new Store(f.host);
  check(JSON.stringify(f.sent.shift()) === '{"get":true}' && !store.connected, "store: asks for the state, not connected yet");
  const T = Array.from({ length: 17 }, (_, i) => DEFAULTS[`T${i}`] ?? 0);
  const C = Array.from({ length: 38 }, (_, i) => DEFAULTS[`C${i}`] ?? 0);
  const TE = T.slice();
  TE[3] = 7.5;
  f.state({ enabled: false, T, C, TE, weather: "KIND: continental haze" });
  check(store.connected && store.state.get().enabled === false && store.state.get().weather === "KIND: continental haze",
        "store: connected, the switch, the weather");
  check(store.raw("T3") === DEFAULTS.T3 && store.fromWeather("T3") === 7.5, "store: T3 from the ini, 7.5 from the METAR");

  const c2 = store.key("C2");
  store.set("C2", 0.3, true);
  store.set("C2", 0.35, true);
  store.set("T9", 0.6, true);
  check(f.sent.length === 0 && c2.get() === 0.35 && store.raw("T9") === 0.6, "store: a drag shows at once, isn't sent at once");
  await sleep(200);
  check(f.sent.length === 2 && JSON.stringify(f.sent[0]) === '{"set":{"C2":0.35}}'
        && JSON.stringify(f.sent[1]) === '{"set":{"T9":0.6}}',
        `store: a drag sent a moment later, its last value: ${JSON.stringify(f.sent)}`);
  f.sent.length = 0;
  const echo = C.slice();
  echo[2] = 0.5;
  f.state({ T, C: echo, TE });
  check(store.raw("C2") === 0.35 && c2.get() === 0.35, "store: an answer from before the change doesn't undo it");
  const confirmed = C.slice();
  confirmed[2] = 0.35;
  f.state({ T, C: confirmed, TE });
  f.state({ T, C: echo, TE });
  check(store.raw("C2") === 0.5 && c2.get() === 0.5, "store: once the add-on has it, its value counts (F10 read the file again)");
  store.set("C2", 0.42);
  check(JSON.stringify(f.sent.pop()) === '{"set":{"C2":0.42}}', "store: a change that isn't a drag is sent at once");
  f.state({ T, C: echo, TE });
  check(store.raw("C2") === 0.42, "store: unconfirmed, it stands ...");
  await sleep(1600);
  f.state({ T, C: echo, TE });
  check(store.raw("C2") === 0.5, "store: ... until 1.5 s after its last change");
  store.set("C2", 0.123456);
  check(JSON.stringify(f.sent.pop()) === '{"set":{"C2":0.1235}}', "store: values as tunables.ini keeps them (4 decimals)");
  check(store.changedFromDefaults().indexOf(`C2 = 0.1235 (${DEFAULTS.C2})`) >= 0, "store: the settings changed from the defaults");
  f.state({ T, C, TE });
  store.set("C2", 0.3);
  f.sent.length = 0;
  store.reset(["C2", "C21", "T13"]);
  check(JSON.stringify(f.sent.pop()) === `{"set":{"C2":${DEFAULTS.C2}}}` && store.raw("C2") === DEFAULTS.C2,
        "store: a reset sends the defaults of what differs, in one message");
  store.setEnabled(true);
  check(JSON.stringify(f.sent.pop()) === '{"enabled":true}' && store.state.get().enabled, "store: the mod's switch");
  store.reload();
  check(JSON.stringify(f.sent.pop()) === '{"reload":true}', "store: reload tunables.ini");

  // presets
  const presets = ["Default", "Summer"];
  f.state({ T, C, TE, presets, preset: "Summer", presetSaved: true, presetNote: "Not loaded: your settings aren't saved" });
  check(store.preset === "Summer" && store.presetSaved && store.canSaveInPlace
        && store.state.get().presetNote === "Not loaded: your settings aren't saved", "presets: the current one, the note");
  store.set("C64", 0);
  store.set("C60", 3);
  check(store.presetSaved, "presets: a setting presets leave out doesn't make it unsaved");
  // (the add-on's next state, before it has the changes: still saved)
  f.state({ T, C, TE, presets, preset: "Summer", presetSaved: true, presetNote: "Not loaded: your settings aren't saved" });
  check(store.presetSaved && store.unconfirmed, "presets: ... nor while the add-on hasn't confirmed it");
  store.set("C2", 0.4, true);
  check(!store.presetSaved && store.unconfirmed, "presets: a change makes it unsaved at once");
  f.sent.length = 0;
  store.saveAs("Winter");
  check(f.sent.length === 2 && JSON.stringify(f.sent[0]) === '{"set":{"C2":0.4}}'
        && JSON.stringify(f.sent[1]) === '{"savePreset":"Winter"}', "save: a drag's change still waiting is sent first");
  await sleep(200);
  check(f.sent.length === 2, "save: ... and not again");
  store.set("C2", 0.45, true);
  store.load("Default", true);
  check(f.sent.length === 4 && JSON.stringify(f.sent[2]) === '{"set":{"C2":0.45}}'
        && JSON.stringify(f.sent[3]) === '{"loadPreset":"Default","discard":true}', "load: the change waiting first; discarding");
  const loaded = C.slice();
  loaded[2] = 0.5;
  f.state({ T, C: loaded, TE, presets, preset: "Default", presetSaved: true });
  check(store.raw("C2") === 0.5 && !store.unconfirmed, "load: the preset's values show at once, though C2 was just set");
  check(!store.canSaveInPlace, "presets: Default can't be saved into");
  f.sent.length = 0;
  store.saveInPlace();
  check(f.sent.length === 0, "presets: so Save doesn't send (the app asks for a name)");
  f.state({ T, C, TE, presets, preset: "Summer", presetSaved: false });
  store.saveInPlace();
  store.undo();
  check(JSON.stringify(f.sent[0]) === '{"savePreset":"Summer"}'
        && JSON.stringify(f.sent[1]) === '{"loadPreset":"Summer","discard":true}',
        "presets: Save into the current one; Undo loads it again as saved");
  f.sent.length = 0;
  store.load("Summer", false);
  store.remove("Summer");
  store.importPreset();
  store.load("Summer", true, "defaults");
  store.load("Summer", false, "current");
  const msgs = f.sent.map((m) => JSON.stringify(m)).join(" ");
  check(msgs === '{"loadPreset":"Summer"} {"deletePreset":"Summer"} {"importPreset":true} '
        + '{"loadPreset":"Summer","discard":true,"fill":"defaults"} {"loadPreset":"Summer","fill":"current"}',
        `presets: load, delete, import, the gaps filled in (${msgs})`);
  // Community Presets: the add-on's support (its state has presetExport), the requests, what a preset changes
  check(!store.hasCommunity, "community: an add-on without presetExport has no Community Presets");
  f.state({ T, C, TE, presets, presetExport: null });
  check(store.hasCommunity, "community: presetExport null: the add-on has it");
  f.sent.length = 0;
  store.exportPreset("Summer");
  store.addShared("Evening haze", { T3: 9, C47: 1.5 });
  check(f.sent.map((m) => JSON.stringify(m)).join(" ")
        === '{"exportPreset":"Summer"} {"addPreset":{"name":"Evening haze","values":{"T3":9,"C47":1.5}}}',
        `community: export and add (${f.sent.map((m) => JSON.stringify(m)).join(" ")})`);
  store.dispose();
  {
    const { changesFromDefault } = app.community;
    const same = changesFromDefault({ T3: DEFAULTS.T3, C47: DEFAULTS.C47 });
    check(same.lines.length === 0 && same.hidden === 0, "community: a preset like the defaults changes nothing");
    const c = changesFromDefault({ T0: 0, T3: DEFAULTS.T3, C47: 1.5, C37: 0, T2: 0.3 });
    check(c.lines.join(" | ") === "Mod Atmosphere: off | Cloud density: 150 %" && c.hidden === 2,
          `community: changes in the settings' words and units, in the pages' order (${c.lines.join(" | ")}; ${c.hidden})`);
    // what a shared preset would change in the settings as they are: the shown ones by their text (not a float's
    // last digit), the ones it lacks at the defaults, unknown ones left out
    const { changesFromCurrent, OWN_KEYS: own } = app.community;
    const nowVals = { ...DEFAULTS, C47: 0.8, T0: 0, C2: 0.5000001 };
    const shared = {};
    own.forEach((k) => { shared[k] = nowVals[k]; });
    Object.assign(shared, { C47: 1.5, T0: 1, C40: 3 });
    delete shared.C9;  // (lacks Glory: at the default, as adding it fills it)
    const cc = changesFromCurrent(shared, (k) => (k === "C9" ? 2 : nowVals[k]));
    check(cc.lines.join(" | ") === "Mod Atmosphere: on (now off) | Glory: 0.5 (now 2.0) | Cloud density: 150 % (now 80 %)"
          && cc.hidden === 0, `community: changes from the current settings (${cc.lines.join(" | ")}; ${cc.hidden})`);
    const unchanged = changesFromCurrent(shared, (k) => (k === "C9" ? DEFAULTS.C9 : shared[k]));
    const hid = changesFromCurrent({ ...shared, C37: 0, C9: DEFAULTS.C9 }, (k) => shared[k] !== undefined ? shared[k] : DEFAULTS[k], "default");
    check(unchanged.lines.length === 0 && unchanged.hidden === 0 && hid.lines.length === 0 && hid.hidden === 1,
          `community: none when they're the same; hidden ones counted (${unchanged.lines}; ${hid.hidden})`);
    // the list: its address, its pages, and the server's sorting, filtering and search (the harness's stand-in)
    const { listPath, pageCount, queryPresets, PER_PAGE, SORTS } = app.community;
    const q = (o) => ({ sort: "new", versions: [], q: "", page: 1, ...o });
    check(listPath(q({})) === `/v1/presets?sort=new&page=1&per=${PER_PAGE}`, `community: the plain list (${listPath(q({}))})`);
    const path = listPath(q({ sort: "added", versions: ["0.8.0", "0.7.3"], q: "  50% & haze ", page: 3 }));
    check(path === `/v1/presets?sort=added&page=3&per=${PER_PAGE}&version=0.8.0,0.7.3&q=50%25%20%26%20haze`,
          `community: a query's address (${path})`);
    check(pageCount(0, 10) === 1 && pageCount(10, 10) === 1 && pageCount(11, 10) === 2, "community: page count");
    check(SORTS.map((s) => s.by).join() === "new,added,name", "community: the sorts (no ratings)");
    // the installation's ID (sent with shares and updates; README, Rules for sharing): made once, kept in the host's
    // stored data, the same on every later call; a damaged one made anew
    const { installIdOf, INSTALL_ID_KEY } = app.community;
    const kept = {};
    const host = { load: (k) => kept[k], save: (k, v) => { kept[k] = v; } };
    const id1 = installIdOf(host);
    const id2 = installIdOf(host);
    const fresh = installIdOf({ load: () => undefined, save: () => {} });
    kept[INSTALL_ID_KEY] = "not an id";
    const id3 = installIdOf(host);
    check(/^[a-z0-9]{24}$/.test(id1) && id2 === id1 && kept[INSTALL_ID_KEY] === id3 && fresh !== id1
          && /^[a-z0-9]{24}$/.test(id3) && id3 !== "not an id",
          `community: the installation's ID, made once and kept (${id1}, ${id2}, ${id3})`);
    // the presets shared from this PC: their edit keys, read safely from the stored text
    const { mySharesOf } = app.community;
    const mineRead = mySharesOf(JSON.stringify({
      abc123: { id: "abc123", key: "k1", name: "Dusk", author: "me", description: "d", local: "My dusk", at: 5 },
      bad1: { id: "bad1", name: "no key" }, other: { id: "else", key: "k2" }, x: "not an object" }));
    check(Object.keys(mineRead).join() === "abc123" && mineRead.abc123.local === "My dusk" && mineRead.abc123.key === "k1"
          && JSON.stringify(mySharesOf("not json")) === "{}" && JSON.stringify(mySharesOf(undefined)) === "{}",
          `community: this PC's shares, read safely (${JSON.stringify(mineRead)})`);
    const day = 86400000;
    const mk = (i, o) => ({ id: `p${i}`, name: `N${i}`, author: "a", description: "", version: "0.8.0", created: i * day,
                             downloads: 0, values: {}, ...o });
    const all = [mk(1, { name: "beta", downloads: 5 }),
                 mk(2, { name: "Alpha", version: "0.7.3", description: "Soft HAZE" }),
                 mk(3, { name: "gamma", author: "Haze_pilot", downloads: 5 })];
    const names = (o, per) => queryPresets(all, q(o), per).presets.map((p) => p.name).join();
    check(names({}) === "gamma,Alpha,beta" && names({ sort: "added" }) === "gamma,beta,Alpha"
          && names({ sort: "name" }) === "Alpha,beta,gamma", "community: newest, most added (then newest), A-Z");
    check(names({ versions: ["0.7.3"] }) === "Alpha" && names({ versions: ["0.7.3", "0.8.0"] }) === "gamma,Alpha,beta"
          && names({ q: "haze" }) === "gamma,Alpha" && names({ q: "zz" }) === "",
          "community: by version(s); search in any case, in author and description");
    // versions: the same settings as this one's, or not
    const { OWN_KEYS, settingsDiff, compatibleVersions, diffShort, diffNote, sameSettings } = app.community;
    check(OWN_KEYS.length === Object.keys(DEFAULTS).length - 3 && OWN_KEYS.indexOf("C37") >= 0
          && OWN_KEYS.indexOf("C39") < 0 && OWN_KEYS.indexOf("C60") < 0 && OWN_KEYS.indexOf("C64") < 0
          && OWN_KEYS.every((k) => /^(T\d+|C(\d|1[0-2]|1[6-9]|[2-9]\d)\d*)$/.test(k)),
          `community: this version's shared settings: every default but the aircraft's, the radar's and Aircraft lights `
          + `in cloud (${OWN_KEYS.length})`);
    const older = OWN_KEYS.filter((k) => k !== "C9" && k !== "C34" && k !== "T7");
    const d = settingsDiff(older.concat(["C40"]));
    check(d.lacks.join() === "T7,C9,C34" && d.extra.join() === "C40" && !sameSettings(d)
          && sameSettings(settingsDiff(OWN_KEYS.slice().reverse())), `community: settings compared (${JSON.stringify(d)})`);
    const vs = [{ version: "0.9.0", count: 1, keys: OWN_KEYS.concat(["C40"]) }, { version: "0.8.1", count: 2, keys: OWN_KEYS },
                { version: "0.8.0", count: 4, keys: OWN_KEYS }, { version: "0.7.3", count: 3, keys: older }];
    check(compatibleVersions(vs).join() === "0.8.1,0.8.0", "community: compatible versions: the same settings");
    check(diffShort(d) === "lacks 3 settings yours has, 1 setting yours doesn't have" && diffShort(settingsDiff(OWN_KEYS)) === "",
          `community: a version's difference in short (${diffShort(d)})`);
    const note = diffNote(d);
    check(note === "Lacks 3 settings your version has (Glory, Structure inside clouds and 1 the app doesn't show): adding "
          + "it sets them to the mod's defaults. Has 1 setting your version doesn't know: adding it leaves it out.",
          `community: a preset's difference in a sentence (${note})`);
    const p2 = queryPresets(all, q({ sort: "name", page: 2 }), 2);
    check(p2.total === 3 && p2.page === 2 && p2.presets.map((p) => p.name).join() === "gamma", "community: page 2 of 2");
  }

  // settings a preset lacks, and names
  const said = (keys, want) => {
    const got = missingText("Atmo", keys);
    check(got === want, `missing in a line: ${got}`);
  };
  said(["C9"], '"Atmo" has no value for 1 setting: Glory.');
  said(["C34", "C47", "T14", "C32"], '"Atmo" has no value for 4 settings: Cloud density, Structure inside '
    + "clouds, Thunderstorms and 1 the app doesn't show.");
  said(["C2", "C1", "C9", "C12", "C3", "C5", "T14"], '"Atmo" has no value for 7 settings: Silver lining strength, '
    + "Silver lining size, Glory, Your aircraft's shadow on clouds and 3 more.");
  said(["T14", "C35"], "\"Atmo\" has no value for 2 settings the app doesn't show.");
  check(presetName("  My set (2) ") === "My set (2)" && presetName("XP12-like, v2 + haze 'b'") !== "" &&
        presetName("a/b") === "" && presetName(".x") === "" && presetName("x.") === "" &&
        presetName("x".repeat(41)) === "" && presetName("x".repeat(40)) !== "",
        "names: trimmed; a slash, dots at the ends and over 40 characters refused");
  check(presetChar("a") && presetChar("'") && presetChar(" ") && !presetChar("\\") && !presetChar("\"") &&
        !presetChar("ä") && !presetChar(":"), "names: the characters the add-on takes");
  check(sameName("default", PRESET_DEFAULT), "names: case doesn't count");

  // what's new: once per release, until closed (the closed release kept as the SDK's DataStore kept it: JSON)
  check(whatsNewDue(undefined), "what's new: shows on a first start");
  check(closedValue() === JSON.stringify(WHATS_NEW.release) && !whatsNewDue(closedValue()), "what's new: not again once closed");
  check(whatsNewDue('"0.6.1"') && whatsNewDue("not json"), "what's new: shows after an update (and over a value it can't read)");

  {
    const v = (r) => r.split(".").map(Number).reduce((a, n) => a * 1000 + n, 0);
    const order = [WHATS_NEW.release, ...PREVIOUS.map((p) => p.release)];
    check(PREVIOUS.length > 0 && PREVIOUS[0].release === "0.9.0"
          && order.every((r, i) => /^\d+\.\d+\.\d+$/.test(r) && (i === 0 || v(r) < v(order[i - 1])))
          && PREVIOUS[PREVIOUS.length - 1].release === "0.1.0",
          `what's new: the previous versions, newest first, ${PREVIOUS[0].release} down to 0.1.0`);
    check(PREVIOUS.every((p) => p.items.length > 0 && p.items.every(([h, t]) => h && t && !/  /.test(t) && /[.)]$/.test(t))),
          "what's new: each previous version with its items, each a heading and a sentence");
  }
  const labels = TABS.flatMap((t) => t.settings.map((s) => s.label));
  for (const name of ["Haze strength", "Sun-facing cloud sides", "Haze from METAR", "Powder effect",
                      "Aircraft lights in cloud", "Soft cloud edges", "Fix pixelated clouds issue",
                      "Airport lights in fog", "Airport light brightness", "Cloud density"]) {
    check(labels.some((l) => l.startsWith(name)), `what's new: "${name}" is a setting's name in the app`);
  }

  {
  // performance report: the add-on's report (as perf_report_test printed it on the developer's PC) to the sheet
  const system = {
    pc: { gpu: "NVIDIA GeForce RTX 5080", gpuVendor: "NVIDIA", vramGB: 15.6, driver: "621.14",
      cpu: "AMD Ryzen 9 7900X3D 12-Core Processor", threads: 24, ramGB: 64, windows: "Windows 11 (build 26200)" },
    sim: { store: "Microsoft Store", version: "1.9.24.0", output: "3840x2160", packages: ["tritrisim-gfx"], cfg: {
      "Video.AntiAliasing": "DLSS", "Video.DLSSMode": "AUTO", "Video.FrameGeneration": "DLSSG",
      "Video.NBFramesToGenerate": "2", "Video.PrimaryScaling": "1.000000", "Video.VSync": "0", "Video.FrameLimiter": "0",
      "Video.AntiAliasingVR": "TAA", "Video.FrameGenerationVR": "NONE", "Video.PrimaryScalingVR": "0.800000",
      "Graphics.Preset": "Custom", "Graphics.VolumetricClouds.Quality": "3", "Graphics.RaytracedShadows.Enabled": "1",
      "GraphicsVR.Preset": "VRMedium", "GraphicsVR.VolumetricClouds.Quality": "1",
      "GraphicsVR.RaytracedShadows.Enabled": "0" } },
    reshade: { loader: "dxgi.dll", version: "6.8.0.0", effectsOn: 2, addons: ["renodx-msfs2024.addon64", "other.addon64"],
      registerSpace: 51 },
  };
  const result = { fpsOn: 61.24, fpsOff: 80.5, msOn: 16.3, msOff: 12.4, p99On: 21.04, p99Off: 15.5, fpsOn1: 61.0,
    fpsOn2: 61.5, drift: 0.008, framesOn: 980, framesOff: 644, gpuOn: 9.87, gpuOff: 7.12, gpuOn1: 9.8, gpuOn2: 9.94,
    gpuFramesOn: 950, gpuFramesOff: 470, modShaders: 41, modShaderRuns: 236.4 };
  const done = { phase: "done", progress: 1, result, system };
  const ctx = { version: "0.7.1", metar: "LIRF 090920Z 09005KT 9999 BKN040 15/12 Q1025 NOSIG", weather: "LIRF: haze",
    altitudeFt: 5012.4, aglFt: 4890.2, changed: ["C47 = 2 (1)"], defaultPreset: false };
  const answers = { vr: false, weather: "broken or overcast", impression: "noticeable but fine", stutters: "",
    limitedBy: "GPU", comment: "", contact: "" };
  const f = perf.reportFields(done, ctx, answers);
  check(f.kind === "performance-report" && f.version === "0.7.1" && f.fpsOn === 61.2 && f.fpsOff === 80.5
        && f.p99On === 21 && f.driftPct === 0.8 && f.framesOn === 980 && f.framesOff === 644,
        "report: the measurement, as numbers");
  check(f.gpuMsOn === 9.87 && f.gpuMsOff === 7.12 && f.gpuMsOn1 === 9.8 && f.gpuMsOn2 === 9.94 && f.gpuFramesOn === 950
        && f.gpuFramesOff === 470, "report: the GPU time per frame");
  check(f.modShaders === 41 && f.modShaderRuns === 236.4
        && perf.detailsText(done, ctx, answers).includes("The mod's shaders: 41 different ones ran with the mod on, 236 "
          + "times a frame"), "report: how many of the mod's shaders ran");
  const older = perf.reportFields({ ...done, result: { ...result, modShaders: undefined, modShaderRuns: undefined } },
    ctx, answers);
  check(!("modShaders" in older) && !perf.detailsText({ ...done, result: { ...result, modShaders: undefined } }, ctx,
    answers).includes("The mod's shaders"), "report: an add-on that doesn't count them: no count");
  check(perf.reportWarning(result) === "" && perf.reportWarning({ ...result, modShaders: 0 }).startsWith("None of the "
          + "mod's shaders ran") && perf.reportWarning({ ...result, modShaders: undefined }) === "",
        "report: a warning when none of the mod's shaders ran (not when they did, nor when uncounted)");
  check(perf.reportWarning({ ...result, gpuOn1: 9.0, gpuOn2: 11.0 }).includes("differ by 20 %")
        && perf.reportWarning({ ...result, gpuOn1: 9.0, gpuOn2: undefined }) === "",
        "report: a capped frame rate's view change shows in the GPU time (report 50: 7.1 and 9.1 ms)");
  check(perf.reportWarning({ ...result, drift: 0.2 }).startsWith("The view changed while measuring")
        && perf.reportWarning({ ...result, modShaders: 0, drift: 0.2 }).includes(" The view changed"),
        "report: the view changing is pointed out too, after the shaders");
  const noGpu = perf.reportFields({ ...done, result: { ...result, gpuOn: undefined, gpuOff: undefined } }, ctx, answers);
  check(noGpu.gpuMsOn === undefined && noGpu.fpsOn === 61.2, "report: without GPU times, the frame rate only");
  // the mod's compute passes, with and without the mod, and the rest of the frame
  const passes = { clouds: [1.494, 1.412], cloudGen: [0.02, 0.0], sky: [0.66, 0.6], haze: [0.212, 0.15],
    shadows: [0.19, 0.18] };
  const withPasses = perf.reportFields({ ...done, result: { ...result, passes } }, ctx, answers);
  check(withPasses.gpuMsCloudsOn === 1.49 && withPasses.gpuMsCloudsOff === 1.41 && withPasses.gpuMsCloudGenOn === 0.02
        && withPasses.gpuMsSkyOff === 0.6 && withPasses.gpuMsHazeOn === 0.21 && withPasses.gpuMsShadowsOff === 0.18
        && withPasses.gpuMsRestOn === 7.29 && withPasses.gpuMsRestOff === 4.78,
        `report: each pass's GPU time and the rest (${withPasses.gpuMsRestOn}, ${withPasses.gpuMsRestOff})`);
  check(perf.detailsText({ ...done, result: { ...result, passes } }, ctx, answers).includes("GPU time by pass, ms per "
          + "frame with / without the mod: clouds 1.49 / 1.41, cloud generator 0.02 / 0.00, sky 0.66 / 0.60, haze 0.21 "
          + "/ 0.15, cloud shadows 0.19 / 0.18, the rest 7.29 / 4.78"),
        "report: the passes in what will be sent");
  check(!("gpuMsCloudsOn" in f) && !perf.detailsText(done, ctx, answers).includes("by pass")
        && !("gpuMsCloudsOn" in perf.reportFields({ ...done, result: { ...result, passes, gpuOn: undefined } }, ctx,
          answers)), "report: an add-on without the passes, or without GPU times: no pass fields");
  check(perf.summaryText(result).includes("9.9 ms per frame with the mod, 7.1 ms without (+2.7 ms, +39 %)")
        && !perf.summaryText(result).includes("held at"), `report: the summary has the GPU time (${perf.summaryText(result)})`);
  const capped = { ...result, fpsOn: 60, fpsOff: 60, fpsOn1: 60, fpsOn2: 60 };
  check(perf.summaryText(capped).includes("held at about 60 fps") && perf.summaryText(capped).includes("(0 % with the mod)"),
        "report: a capped frame rate is pointed out, the GPU time showing the cost");
  check(!perf.summaryText({ ...result, gpuOn: undefined, gpuOff: undefined }).includes("GPU"),
        "report: without GPU times the summary has none");
  check(f.gpu === "NVIDIA GeForce RTX 5080" && f.vramGB === 15.6 && f.driver === "621.14" && f.cpu.startsWith("AMD Ryzen 9")
        && f.threads === 24 && f.ramGB === 64 && f.windows === "Windows 11 (build 26200)", "report: the PC");
  check(f.store === "Microsoft Store" && f.simVersion === "1.9.24.0" && f.output === "3840x2160" && f.antialiasing === "DLSS AUTO"
        && f.frameGeneration === "DLSSG x2" && f.renderScaling === 100 && f.vsync === "off" && f.frameLimiter === "off" && f.preset === "Custom"
        && f.cloudQuality === "Ultra" && f.rtShadows === "on", `report: the sim's settings (${JSON.stringify(f)})`);
  check(f.reshade === "ReShade 6.8.0.0 (dxgi.dll)" && f.reshadeEffects === 2
        && f.reshadeAddons === "renodx-msfs2024.addon64, other.addon64" && f.registerSpace === 51
        && f.packages === "tritrisim-gfx", "report: ReShade, its add-ons, the Community packages");
  check(f.impression === "noticeable but fine" && f.limitedBy === "GPU" && f.stutters === "" && f.vr === false
        && f.weather === "broken or overcast" && f.modSettings === "C47 = 2 (1)" && f.station === "LIRF"
        && f.altitudeFt === 5012 && f.aglFt === 4890, "report: the answers, the mod's settings, where");
  check(f.simSettings.includes("Video.AntiAliasing DLSS") && !/[A-Z]:\\|Users/.test(JSON.stringify(f)),
        "report: all the sim's settings, and no paths");
  const vr = perf.reportFields(done, ctx, { ...answers, vr: true });
  check(vr.vr === true && vr.antialiasing === "TAA" && vr.frameGeneration === "off" && vr.cloudQuality === "Medium"
        && vr.rtShadows === "off" && vr.renderScaling === 80 && vr.preset === "VRMedium" && vr.vsync === "",
        `report: in VR, the sim's VR settings (${JSON.stringify(vr)})`);
  const odd = perf.reportFields({ ...done, system: { ...system, sim: { ...system.sim, output: "1132x598", packages: [],
    cfg: { "Video.AntiAliasing": "DLSS", "Video.DLSSMode": "DLAA" } }, reshade: { ...system.reshade, loader: "ReShade64.dll",
    effectsOn: 0, addons: [] } } }, { ...ctx, defaultPreset: true }, answers);
  check(odd.output === "1132x598" && odd.antialiasing === "DLSS DLAA" && odd.reshade.startsWith("OptiShade")
        && odd.cloudQuality === "" && odd.renderScaling === undefined && odd.reshadeAddons === "none"
        && odd.modSettings === "Default preset", "report: an odd window size, DLAA, OptiShade, no cloud setting");
  check(perf.sendOutcome({ status: 200, text: '{"ok":true}' }).ok
        && !perf.sendOutcome({ status: 200, text: "<html><title>Please Complete</title>" }).ok
        && perf.sendOutcome({ status: 200, text: '{"ok":false,"error":"no impression"}' }).why.includes("no impression")
        && perf.sendOutcome({ status: 0, text: "" }).why.includes("no answer"),
        "report: only the sheet's ok counts as sent (a page with HTTP 200 doesn't)");

  // the sheet's script (tools/perf_report_sheet.gs), in a stand-in for Apps Script
  const sheetScript = () => {
    const rows = [];
    const appended = [];  // as the script appends them, before Sheets reads them
    const sheet = {
      getLastRow: () => rows.length,
      getLastColumn: () => (rows.length > 0 ? rows[0].length : 0),
      getRange: (r, c, nr, nc) => ({
        getValues: () => [Array.from({ length: nc }, (_, i) => (rows[r - 1] ?? [])[c - 1 + i] ?? "")],
        setValues: (v) => { rows[r - 1] = v[0].slice(); return { setFontWeight: () => {} }; },
      }),
      setFrozenRows: () => {},
      // like Sheets: a leading apostrophe keeps text as it is and isn't part of the value
      appendRow: (row) => {
        appended.push(row);
        rows.push(row.map((v) => (typeof v === "string" && v.startsWith("'") ? v.slice(1) : v)));
      },
    };
    const cache = new Map();
    const env = {
      ContentService: { MimeType: { JSON: "json", JAVASCRIPT: "js" }, createTextOutput: (text) => ({ text, setMimeType() { return this; } }) },
      SpreadsheetApp: { getActiveSpreadsheet: () => ({ getSheetByName: () => sheet, insertSheet: () => sheet }) },
      LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock: () => {} }) },
      CacheService: { getScriptCache: () => ({ get: (k) => cache.get(k) ?? null, put: (k, v) => cache.set(k, v) }) },
      Utilities: { formatDate: () => "2026-11-09 12:00:00" },
      Date: class extends Date { static now() { return 1794200000000; } },
    };
    vm.createContext(env);
    vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "..", "..", "..", "tools", "perf_report_sheet.gs"), "utf8"), env);
    return { env, rows, appended };
  };
  const gs = sheetScript();
  const gsPost = (body) => JSON.parse(gs.env.doPost({ postData: { contents: body } }).text);
  check(JSON.parse(gs.env.doGet().text).ok === true && gs.rows.length === 0, "sheet: GET answers ok and writes nothing");
  check(gsPost(JSON.stringify(f)).ok === true && gs.rows.length === 2, "sheet: a report adds the header and one row");
  const head = gs.rows[0];
  const col = (label, n = 1) => gs.rows[n][head.indexOf(label)];
  check(col("FPS with the mod") === 61.2 && col("FPS without") === 80.5 && col("Change with the mod (%)") === -24
        && col("GPU") === "NVIDIA GeForce RTX 5080" && col("VR") === "no" && col("Mod settings") === "C47 = 2 (1)"
        && col("Received (UTC)") === "2026-11-09 12:00:00" && col("Render scaling (%)") === 100
        && col("MSFS store") === "Microsoft Store" && col("MSFS version") === "1.9.24.0"
        && col("GPU ms per frame, with") === 9.87 && col("GPU ms per frame, without") === 7.12
        && col("GPU time change with the mod (%)") === 38.6 && col("GPU frames timed without") === 470
        && col("Mod shaders that ran") === 41 && col("Mod shader runs per frame") === 236.4
        && head.indexOf("Mod shaders that ran") > head.indexOf("Other fields"),
        `sheet: the row under its headers (${JSON.stringify(gs.rows[1])})`);
  check(col("Other fields") === "", `sheet: every key the app sends has its column (${col("Other fields")})`);
  const raw = (label, n = 0) => gs.appended[n][head.indexOf(label)];
  check(raw("Mod version") === "'0.7.1" && raw("MSFS version") === "'1.9.24.0" && raw("GPU") === "'NVIDIA GeForce RTX 5080"
        && raw("Received (UTC)") === "2026-11-09 12:00:00" && raw("FPS with the mod") === 61.2 && raw("Comment") === "",
        "sheet: text goes in as text (the version isn't read as a date), the time as a time, numbers as numbers");
  check(gsPost("nonsense").ok === false
        && gsPost('{"kind":"performance-report","version":"0.7.1","fpsOn":5000,"fpsOff":60,"impression":"too slow to use"}')
          .ok === false
        && gsPost(JSON.stringify({ ...f, impression: "great" })).ok === false
        && gsPost(JSON.stringify({ ...f, kind: "other" })).ok === false && gs.rows.length === 2,
        "sheet: what doesn't look like a report is turned away");
  gsPost(JSON.stringify({ ...f, comment: '=IMPORTXML("http://example.test")', contact: "x".repeat(5000), newKey: 1 }));
  check(raw("Comment", 1) === `'=IMPORTXML("http://example.test")`
        && col("Comment", 2) === `=IMPORTXML("http://example.test")` && col("Contact", 2).length === 1000
        && col("Other fields", 2) === '{"newKey":1}', "sheet: formulas stay text, long text is cut, new keys are kept");
  let accepted = 0;
  for (let i = 0; i < 25; i++) {
    accepted += gsPost(JSON.stringify(f)).ok ? 1 : 0;
  }
  check(accepted === 18 && gs.rows.length === 21, `sheet: at most 20 reports a minute (${accepted} more taken)`);
  const gs3 = sheetScript();
  const gsGet = (parameter) => gs3.env.doGet({ parameter }).text;
  const gsPost3 = (body) => JSON.parse(gs3.env.doPost({ postData: { contents: body } }).text);
  check(gsPost3(JSON.stringify({ ...f, id: "abcdef0123456789xyz0" })).ok === true
        && gsGet({ confirm: "abcdef0123456789xyz0", callback: "cb_1" }) === 'cb_1({"ok":true});'
        && gsGet({ confirm: "zzzzzzzzzzzzzzzzzzzz", callback: "cb_1" }) === 'cb_1({"ok":false,"error":"not received"});',
        "sheet: a report's id confirms it as JSONP; an unknown id isn't received");
  check(gsPost3(JSON.stringify({ ...f, id: "abcdef0123456789xyz0" })).ok === true && gs3.rows.length === 2,
        "sheet: the same report (id) twice is kept once");
  check(gsPost3(JSON.stringify({ ...f, id: "rejected000000000000", impression: "great" })).ok === false
        && gsGet({ confirm: "rejected000000000000" }) === '{"ok":false,"error":"no impression"}',
        "sheet: a report turned away gives its reason to the confirmation too");
  check(gsGet({ confirm: "x", callback: "alert(1)//" }) === '{"ok":false,"error":"no such report"}'
        && JSON.parse(gsGet({})).ok === true && gs3.rows.length === 2,
        "sheet: a callback that isn't a plain name gets plain JSON; GET writes nothing");
  check(/^[a-z0-9]{20}$/.test(perf.newReportId()) && perf.newReportId(() => 0.999999) === "99999999999999999999",
        "report: ids of 20 letters and digits");
  check(perf.weatherKind("KJFK 091051Z 18010KT 10SM FEW250 12/03 A3012") === "few or scattered clouds"
        && perf.weatherKind("EGLL 091050Z 24012KT 9999 -RA BKN012 OVC020 10/08 Q1008") === "broken or overcast"
        && perf.weatherKind("WMKK 090900Z 00000KT 8000 -TSRA FEW008 FEW017CB SCT028 27/25 Q1007") === "thunderstorms"
        && perf.weatherKind("LEMD 091030Z 03005KT CAVOK 14/02 Q1027 NOSIG") === "clear"
        && perf.weatherKind("EDDK 091050Z 09004KT 9999 FEW030 07/05 Q1019 TEMPO BKN012") === "few or scattered clouds",
        "report: the weather from the METAR (TEMPO doesn't count)");
  check(perf.station("METAR EDDK 091050Z 09004KT") === "EDDK" && perf.station("LIRF 090920Z") === "LIRF"
        && perf.station("") === "", "report: the station from the METAR");

  // the model: start, the add-on's phases, the review, sending (to the sheet's script above)
  let t = 0;
  const sent = [];
  const posted = [];
  // like the sim's browser: the post arrives, its answer can't be read, the JSONP confirmation can
  let reachable = true;
  let readable = false;
  let lost = false;
  const confirms = [];
  let waits = 0;
  const sheet2 = sheetScript();
  const model = new perf.PerfReportModel((d) => sent.push(d), () => ctx, {
    post: async (url, body) => {
      posted.push([url, body]);
      if (!reachable || lost) {
        return { status: 0, text: "" };
      }
      const text = sheet2.env.doPost({ postData: { contents: body } }).text;
      return readable ? { status: 200, text } : { status: 0, text: "" };
    },
    confirm: async (url, id) => {
      confirms.push([url, id]);
      if (!reachable) {
        return { status: 0, text: "" };
      }
      const js = sheet2.env.doGet({ parameter: { confirm: id, callback: "cb" } }).text;
      return { status: 200, text: js.slice(3, -2) };
    },
    wait: async () => { waits++; },
  }, () => t, "https://script.example.test/exec");
  model.show();
  model.start();
  check(model.step.get() === "measuring" && JSON.stringify(sent.pop()) === '{"measure":true}', "model: Start asks the add-on");
  model.onReport({ phase: "done", progress: 1, result, system });
  check(model.step.get() === "measuring", "model: an earlier result doesn't count before the new measurement started");
  model.onReport({ phase: "off", progress: 0.5 });
  check(model.progress.get() === 0.5 && model.phase.get() === "off", "model: the add-on's progress");
  model.onReport(done);
  check(model.step.get() === "review" && model.weather.get() === "broken or overcast" && model.summary.get().includes("-24 %"),
        `model: the result to review (${model.summary.get()})`);
  check(model.details.get().includes("GPU time per frame: 9.87 ms with the mod (9.80 and 9.94), 7.12 ms without"),
        "model: the details have the GPU time");
  check(model.warning.get() === "" && model.details.get().includes("RTX 5080")
        && model.details.get().includes("Sim: Microsoft Store 1.9.24.0, picture 3840x2160"),
        "model: no warning, the details shown (with the sim's version)");
  await model.send();
  check(model.step.get() === "review" && model.note.get() !== "" && posted.length === 0, "model: Send needs the impression");
  model.impression.set("too slow to use");
  model.vr.set(true);
  check(model.details.get().includes("in VR"), "model: the details follow the answers");
  await model.send();
  check(model.step.get() === "sent" && posted.length === 1 && posted[0][0] === "https://script.example.test/exec"
        && JSON.parse(posted[0][1]).impression === "too slow to use" && JSON.parse(posted[0][1]).vr === true
        && sheet2.rows.length === 2 && confirms.length === 1 && confirms[0][1] === JSON.parse(posted[0][1]).id,
        "model: Send posts the report, the sheet takes it, and its id confirms it (the answer unreadable)");
  readable = true;
  await model.send();
  const idOf = (k) => JSON.parse(posted[k][1]).id;
  check(model.step.get() === "sent" && sheet2.rows.length === 2 && confirms.length === 1 && idOf(1) === idOf(0),
        "model: the same measurement sent again keeps its id, and the sheet one row (a readable answer: no confirmation)");
  readable = false;
  model.show();
  model.start();
  model.onReport({ phase: "on", progress: 0.2 });
  model.onReport(done);
  model.impression.set("too slow to use");
  lost = true;
  await model.send();
  check(model.step.get() === "failed" && model.note.get().includes("not received") && confirms.length === 3
        && waits === 1 && sheet2.rows.length === 2 && idOf(2) !== idOf(0),
        "model: a new measurement, a new id; a post that never arrived is asked about twice, then failed");
  lost = false;
  await model.send();
  check(model.step.get() === "sent" && sheet2.rows.length === 3 && idOf(3) === idOf(2),
        "model: Try again sends the same id, so a post that did arrive isn't kept twice");
  reachable = false;
  model.show();
  model.start();
  model.onReport({ phase: "on", progress: 0.2 });
  model.onReport({ ...done, result: { ...result, drift: 0.2 } });
  check(model.warning.get().includes("20 %"), "model: a changing view is pointed out");
  model.impression.set("noticeable but fine");
  await model.send();
  check(model.step.get() === "failed" && model.note.get().includes("no answer"), "model: a failed send says so");
  model.show();
  check(model.step.get() === "intro", "model: opened again after a send, it starts over");
  model.start();
  model.onReport({ phase: "settleOn", progress: 0.01 });
  model.onReport({ phase: "stopped", progress: 0 });
  check(model.step.get() === "intro" && model.note.get().startsWith("Stopped"), "model: stopped by the switch");
  model.start();
  model.close();
  check(!model.open.get() && model.step.get() === "intro" && JSON.stringify(sent.pop()) === '{"measure":false}',
        "model: closing during a measurement stops it");
  model.show();
  model.start();
  t += 7000;
  model.onReport(undefined);
  check(model.step.get() === "intro" && model.note.get().includes("install the mod again"),
        "model: an add-on without the report is pointed out");
  const noUrl = new perf.PerfReportModel(() => {}, () => ctx, undefined, () => 0, "");
  noUrl.show();
  noUrl.start();
  noUrl.onReport({ phase: "on", progress: 0.5 });
  noUrl.onReport(done);
  noUrl.impression.set("noticeable but fine");
  await noUrl.send();
  check(noUrl.step.get() === "failed" && noUrl.note.get().includes("no address"), "model: without an address it says so");
  }

  // hotkeys (src/hotkeys.ts): the actions, the add-on's notes, other add-ons' keys, the store's messages
  {
    const names = hk.HOTKEY_ACTIONS.map((a) => a.name);
    check(JSON.stringify([...names].sort()) ===
          JSON.stringify(["capture", "cloudFog", "gpuTimes", "pause", "record", "reload", "toggle"]),
          "hotkeys: the add-on's seven actions (hotkeys.h kNames)");
    check(hk.DEFAULT_HOTKEYS.toggle === "Ctrl+Shift+F9" && hk.DEFAULT_HOTKEYS.reload === "Ctrl+Shift+F10" &&
          hk.DEFAULT_HOTKEYS.capture === "Ctrl+Shift+F11" && hk.DEFAULT_HOTKEYS.gpuTimes === "Ctrl+Shift+F12" &&
          hk.DEFAULT_HOTKEYS.cloudFog === "", "hotkeys: the shipping keys, Cloud density's none (hotkeys.cpp defaults)");
    check(hk.HOTKEY_ACTIONS.filter((a) => a.developer).map((a) => a.name).join() === "pause,record" &&
          !("pause" in hk.DEFAULT_HOTKEYS) && !("record" in hk.DEFAULT_HOTKEYS),
          "hotkeys: the pause and the recorder are for development, not among the shipping keys");
    const keys = { ...hk.DEFAULT_HOTKEYS, cloudFog: "Ctrl+Shift+F8" };
    check(hk.hotkeyNoteText("set:cloudFog", keys) === "Cloud density on/off: Ctrl+Shift+F8.", "note: set");
    check(hk.hotkeyNoteText("cleared:capture", keys) === "Capture: no key now.", "note: cleared");
    check(hk.hotkeyNoteText("taken:reload", keys).includes("already belong to Reload tunables.ini"), "note: taken");
    check(hk.hotkeyNoteText("unusable:Shift+G", keys).startsWith("Shift+G can't be a hotkey"), "note: unusable");
    check(hk.hotkeyNoteText("timeout", keys).includes("15 seconds"), "note: timeout");
    check(hk.hotkeyNoteText("cancelled", keys) === "" && hk.hotkeyNoteText("", keys) === "", "note: nothing to say");
    const glass = [{ addon: "Glass Cockpit DLSS Fix", what: "its overlay on/off", keys: "Ctrl+Shift+F9" },
                   { addon: "Glass Cockpit DLSS Fix", what: "its green tint", keys: "Ctrl+Shift+F11" }];
    const clashes = hk.hotkeyClashes(hk.DEFAULT_HOTKEYS, glass);
    check(clashes.length === 2 && clashes[0].includes("Ctrl+Shift+F9 for its overlay on/off") &&
          clashes[0].includes("Give Mod on/off") && clashes[1].includes("its green tint") && clashes[1].includes("Give Capture"),
          "clashes: the glass fix's defaults against the mod's");
    check(hk.hotkeyClashes({ ...hk.DEFAULT_HOTKEYS, toggle: "Ctrl+Alt+F9", capture: "" }, glass).length === 0,
          "clashes: none once the mod's keys moved (or are none)");
    check(hk.hotkeyClashes({ toggle: "ctrl + shift + f9" }, glass).length === 1, "clashes: case and spaces don't matter");
    check(hk.hotkeyClashes({ cloudFog: "" }, [{ addon: "X", what: "y", keys: "" }]).length === 0, "clashes: none and none don't clash");

    const g = fakeHost();
    const m = new Store(g.host);
    g.sent.length = 0;
    g.state({ T, C, TE, hotkeys: keys, learning: "", hotkeyNote: "set:cloudFog", cloudFogOff: true, otherHotkeys: glass });
    m.learnHotkey("toggle");
    check(m.state.get().learning === "toggle" && JSON.stringify(g.sent.pop()) === '{"learnHotkey":"toggle"}',
          "store: learning a key (shown at once)");
    m.learnHotkey("");
    check(m.state.get().learning === "" && JSON.stringify(g.sent.pop()) === '{"learnHotkey":""}', "store: cancelled");
    m.setHotkey("cloudFog", "");
    check(JSON.stringify(g.sent.pop()) === '{"setHotkey":{"cloudFog":""}}', "store: a key cleared");
    m.setHotkey("toggle", "Ctrl+Shift+F9");
    check(JSON.stringify(g.sent.pop()) === '{"setHotkey":{"toggle":"Ctrl+Shift+F9"}}', "store: a key set (Default)");
    m.setCloudFogOff(false);
    check(m.state.get().cloudFogOff === false && JSON.stringify(g.sent.pop()) === '{"cloudFogOff":false}',
          "store: Cloud density on again");
    m.dispose();
  }

  {
    // the METAR in plain words (src/ui/metar.ts)
    const { decode, layersText, feet } = app.metar;
    const d = decode("METAR EDDK 201250Z AUTO 22003KT 170V270 9999 -SHRA BKN015 BKN019 BKN034 FEW///TCU 09/08 Q1001 "
                     + "BECMG 34006KT BKN008");
    check(d.station === "EDDK" && d.time === "20th, 12:50 UTC" && d.auto && d.wind === "220° 3 kt (varying 170-270°)"
          && d.visibility === "10 km or more" && d.weather.join() === "light rain showers"
          && layersText(d) === "broken 1,500 ft, broken 1,900 ft, broken 3,400 ft"
          && d.temperature === "9 °C, dew point 8 °C" && d.pressure === "1001 hPa",
          `metar: a European report, its trend left out (${JSON.stringify(d)})`);
    const us = decode("KSUA 201347Z 23006G18KT 1 1/2SM BR OVC003CB 22/22 A2991 RMK AO2 SLP127");
    check(us.wind === "230° 6 kt, gusts 18 kt" && us.visibility === "1.5 mi" && us.weather.join() === "mist"
          && layersText(us) === "overcast 300 ft (CB)" && us.pressure === "29.91 inHg",
          `metar: a US report, miles and inches, remarks left out (${JSON.stringify(us)})`);
    const ok = decode("LIRF 090920Z 00000KT CAVOK M02/M05 Q1025 NOSIG");
    check(ok.wind === "calm" && ok.visibility === "10 km or more" && layersText(ok) === "no cloud below 5,000 ft"
          && ok.temperature === "-2 °C, dew point -5 °C", "metar: CAVOK, calm, below zero");
    const fog = decode("EGLL 201320Z VRB02KT 0200 R27L/0350N FG VV001 05/05 Q1012");
    check(fog.wind === "variable 2 kt" && fog.visibility === "200 m" && fog.weather.join() === "fog"
          && layersText(fog) === "sky obscured, vertical visibility 100 ft", "metar: fog, runway range left out");
    const ts = decode("KMIA 201853Z 11012KT 10SM +TSRA VCSH SCT020CB 26/23 A2993");
    check(ts.weather.join(" | ") === "heavy thunderstorm with rain | showers nearby",
          `metar: thunderstorm and showers nearby (${ts.weather.join(" | ")})`);
    const more = decode("ENGM 201320Z 03012KT 3000 FZRA BCFG BLSN VCTS -SHSN BKN008 M01/M02 Q0998");
    check(more.weather.join(" | ") === "freezing rain | patches of fog | blowing snow | thunderstorm nearby | light snow showers",
          `metar: descriptors in plain word order (${more.weather.join(" | ")})`);
    check(feet(12500) === "12,500 ft" && decode("garbage").weather.length === 0, "metar: thousands, and nonsense ignored");
    // the flight category: the worse of the ceiling (the lowest broken, overcast or vertical visibility) and the
    // visibility; LIFR < 500 ft or 1 mi, IFR < 1,000 ft or 3 mi, MVFR to 3,000 ft or 5 mi
    const { flightCategory, hazeReading } = app.metar;
    const cat = (m) => flightCategory(decode(m));
    check(d.ceilingFt === 1500 && d.visibilityM === 10000 && cat("EDDK 201250Z 22003KT 9999 -SHRA BKN015 09/08 Q1001")
          === "MVFR" && cat("LIRF 090920Z 00000KT CAVOK M02/M05 Q1025") === "VFR" && us.ceilingFt === 300
          && flightCategory(us) === "LIFR" && fog.ceilingFt === 100 && flightCategory(fog) === "LIFR"
          && flightCategory(ts) === "VFR" && flightCategory(more) === "IFR",
          "metar: flight categories (ceiling 1,500 MVFR, CAVOK VFR, 300 ft LIFR, fog LIFR, 10SM with SCT VFR, 3000 m IFR)");
    check(cat("EDDF 201250Z 25010KT 9999 SCT040 BKN031 10/05 Q1015") === "VFR"
          && cat("EDDF 201250Z 25010KT 9999 BKN030 10/05 Q1015") === "MVFR"
          && cat("EDDF 201250Z 25010KT 9000 FEW040 10/05 Q1015") === "VFR"
          && cat("EDDF 201250Z 25010KT 8000 BR FEW040 10/05 Q1015") === "MVFR"
          && cat("EDDF 201250Z 25010KT 6000 FEW040 10/05 Q1015") === "MVFR"
          && cat("EDDF 201250Z 25010KT 2500 BR OVC009 10/05 Q1015") === "IFR"
          && cat("EDDF 201250Z 25010KT 1500 BR OVC009 10/05 Q1015") === "LIFR"
          && cat("KJFK 201251Z 31008KT 1/2SM FG OVC002 10/09 A3001") === "LIFR"
          && cat("EDDF 201250Z 25010KT 10/05 Q1015") === undefined,
          "metar: the limits (3,100 ft VFR, 3,000 ft MVFR, 9 km VFR, 8 km (4.97 mi) MVFR, 6 km MVFR, 900 ft IFR, 1,500 m (0.93 mi) LIFR, a half mile LIFR, nothing: none)");
    // where on the scale: LIFR at zero visibility 0, VFR at CAVOK 100, a quarter each, the worse of ceiling and
    // visibility within its category's quarter
    const { categoryPosition } = app.metar;
    const pos = (m) => Math.round(categoryPosition(decode(m)) * 10) / 10;
    check(pos("LIRF 090920Z 00000KT CAVOK M02/M05 Q1025") === 100
          && pos("EGLL 201320Z VRB02KT 0000 FG VV000 05/05 Q1012") === 0
          && pos("KJFK 201251Z 31008KT 1/2SM FG OVC002 10/09 A3001") === 10
          && pos("EDDF 201250Z 25010KT 9999 BKN020 10/05 Q1015") === 62.5
          && pos("EDDF 201250Z 25010KT 9999 BKN040 10/05 Q1015") === 87.5
          && pos("EDDF 201250Z 25010KT 9999 BKN030 10/05 Q1015") === 74.9
          && pos("EDDF 201250Z 25010KT 2000 BR FEW040 10/05 Q1015") === 28
          && categoryPosition(decode("EDDF 201250Z 25010KT 10/05 Q1015")) === undefined,
          "metar: the scale's position (CAVOK 100, fog 0, a half mile under 200 ft 10, 2,000 ft 62.5, 4,000 ft 87.5, "
          + "3,000 ft still MVFR, 2 km 28, nothing: none)");
    const r1 = hazeReading("EDDK (+3): continental haze, visibility ~25 km, humidity 87%");
    const r2 = hazeReading("LIRF: smoke (FU), visibility ~6 km, humidity 40%");
    check(r1.kind === "continental haze" && r1.visibility === "~25 km" && r1.humidity === "87%" && r1.stations === 4
          && r2.kind === "smoke (FU)" && r2.visibility === "~6 km" && r2.stations === 1 && hazeReading("") === undefined,
          `metar: the add-on's haze reading taken apart (${JSON.stringify(r1)} ${JSON.stringify(r2)})`);

    // ... and whether GitHub has a newer release (src/ui/update.ts)
    const up = app.update;
    check(up.newer("v0.8.0", "0.7.3") && up.newer("v0.7.10", "0.7.9") && up.newer("1.0.0", "0.9.9")
          && !up.newer("v0.7.3", "0.7.3") && !up.newer("v0.7.2", "0.7.3") && !up.newer("v0.8.0", "dev (harness)")
          && !up.newer(undefined, "0.7.3") && !up.newer("latest", "0.7.3") && up.newer("v.0.8.0", "v.0.7.3"),
          "update: newer only when the release's version is higher (10 > 9; not a version: no)");
    const bugUrl = up.bugReportUrl({ app: "0.8.0", addon: "0.8.0", modOn: true });
    const bugBody = decodeURIComponent(bugUrl.split("?body=")[1]);
    check(bugUrl.startsWith("https://github.com/tomwhoca/AtmosphereMod/issues/new?body=") && bugBody.indexOf("### What happened") === 0
          && /EFB app 0\.8\.0 . add-on 0\.8\.0 . the mod on$/.test(bugBody)
          && /add-on not connected$/.test(decodeURIComponent(up.bugReportUrl({ app: "0.8.0" }).split("?body=")[1])),
          "update: a bug report's address, the template and the versions filled in");
  }

  // ---- the Performance Guide (src/guide.ts, made from docs/performance.md by tools/build_efb.py)
  {
    const { GUIDE, GUIDE_TITLE } = app.guide;
    const texts = GUIDE.flatMap((b) => b.items || [b.t || b.alt]);
    const all = texts.join("\n");
    const imgs = GUIDE.filter((b) => b.k === "img").map((b) => b.name);
    check(GUIDE_TITLE === "Performance Guide" && GUIDE.length > 20 && imgs.length >= 8
          && GUIDE.filter((b) => b.k === "h2").length >= 4,
          `guide: a title, headings, text and charts (${GUIDE.length} blocks, ${imgs.length} charts)`);
    check(new Set(imgs).size === imgs.length && imgs.every((n) => /^[a-z0-9-]+$/.test(n))
          && GUIDE.filter((b) => b.k === "img").every((b) => b.alt.length > 10),
          "guide: each chart once, a plain name, a description");
    check(texts.every((t) => t.split("**").length % 2 === 1),
          "guide: each **bold** closed");
    const leftover = ["](", "<picture", "<!--", "repo only", "`"].filter((m) => all.indexOf(m) >= 0);
    check(leftover.length === 0, `guide: no Markdown or HTML left in the app's text (${leftover.join(" ")})`);
    const words = all.replace(/\*\*/g, "").toLowerCase();
    const banned = [/\bradar\b/, /\ba\/b\b/, /\bwe\b/, /\bour\b/, /\bus\b/, /developer=/].filter((re) => re.test(words));
    check(banned.length === 0, `guide: nothing unreleased, no dev aids, "I" not "we" (${banned.join(" ")})`);
  }

  fs.rmSync(out, { force: true });
  console.log(failures ? "FAILED" : "all checks passed");
  process.exit(failures ? 1 : 0);
})();
