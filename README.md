# AtmosphereMod

![AtmosphereMod: experimental sky, lighting and cloud shaders for MSFS 2024](Screenshots/cover.png)

AtmosphereMod is an experimental ReShade add-on for **Microsoft Flight
Simulator 2024**. It aims to give the sim more realistic atmosphere and cloud
rendering, and consists of several components:

- **Haze.** MSFS 2024 does show atmospheric haze, to a certain extent. Visually
  it isn't convincing, and it is partly wrong in its calculation and its
  atmospheric behaviour:
  - it is the same haze on every flight, whatever the weather report says;
  - it is grey at every wavelength;
  - it thins out evenly with height, with no top, so there is no haze layer,
    no haze dome over the ground and no haze line on the horizon from cruise
    altitude.

  The mod replaces it with a layered haze, coloured by the kind of particles
  in it and set from the weather. It applies the same haze to the sky, the
  terrain and the clouds.
- **Sky colours.** A sim renders light in red, green and blue only, so it
  needs one value per colour for how strongly the air scatters sunlight and
  ozone absorbs it. MSFS takes them from ARPC, which averages the measured
  spectra over each colour. The mod's values are fitted so that the sim's sky
  matches the same sky computed across the whole spectrum. That is closest to
  real at low sun and dusk, when ozone keeps the sky overhead blue; the amount
  of ozone follows the season and latitude. A daylight white balance makes
  sunlight read as white.
- **Cloud lighting.** MSFS lights its volumetric clouds with a mild forward
  scattering and simple stand-ins for the light bounced inside them, which
  gives evenly lit, "cotton-ball" clouds. Silver linings are weak, and there
  is no glory and no shadow of your aircraft on the clouds. The mod changes
  how MSFS's own cloud renderer lights the clouds, to look more like real
  ones.
- **Cloud forming** (very experimental). This is just the beginning of
  experimenting with cloud shapes. MSFS's live-weather clouds are far thinner
  than real ones, puffy all over, and only loosely follow the real weather
  reports. The mod makes clouds more solid with flat bases, pulls the clouds
  near weather stations toward the layers their METARs report, and can grow
  thunderstorms where the reports show them.
- **METAR passing.** MSFS 2024 gives the METARs of its live weather only to
  JavaScript running inside the sim, not to add-ons like this one. A small
  EFB app, included with the mod, fetches them and passes them on. They drive
  the haze and the cloud forming. The same app shows how the weather is
  drawn, holds the mod's settings and your presets, and has
  **Community Presets**, where pilots share theirs.

> **Use at your own risk.** AtmosphereMod is an unofficial, experimental mod,
> provided as is, without any warranty. It has been developed and tested on a
> single PC. On other hardware or drivers it may not work, may show graphical
> errors, may crash the sim or may cost performance. See the
> [disclaimer](#disclaimer).

## Screenshots

Taken with live weather, each pair a few seconds apart with the mod off and
on, on two days. The settings were the shipping ones except:

- **9 November 2026**, with 0.7.0 (Cologne, Mumbai, Canberra, Stavanger and
  Vigo): solid clouds 2 (0.5 by default), crisper cloud edges 2 (off by
  default), Sun-facing cloud sides 40 % with Powder effect 0 %, haze strength
  105 % (75 % in Cologne and Mumbai), sun glare in haze 30 % (57 % by
  default), a 60 km station radius and small changes to the cloud lighting.
- **26 October 2026** (the thunderstorms on 29 October), the others: solid
  clouds 4 (2 by default then), crisper cloud edges 2 and small changes to the
  cloud lighting.

### Haze

<table>
  <tr>
    <th width="50%">Mod off (MSFS 2024)</th>
    <th width="50%">Mod on</th>
  </tr>
  <tr>
    <td><img src="Screenshots/haze-monterrey-off.jpg" alt="Mod off: Monterrey, humid haze at 8 km"></td>
    <td><img src="Screenshots/haze-monterrey-on.jpg" alt="Mod on: Monterrey, humid haze at 8 km"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Monterrey</b>, humid haze at 8 km: a bright, milky haze, with the mountains fading into it. MSFS shows clear air under a dark overcast.<br><sub>METAR <code>MMMY 261340Z 00000KT 5SM BKN020 BKN080 20/19 A3022 RMK 8/530 HZY</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/haze-cologne-off.jpg" alt="Mod off: Cologne, humid air with 10 km or more"></td>
    <td><img src="Screenshots/haze-cologne-on.jpg" alt="Mod on: Cologne, humid air with 10 km or more"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Cologne</b>, humid air under an overcast, with 10 km or more reported: a light haze over the city and the Rhine, with the distance fading. MSFS's view is clear to the horizon.<br><sub>METAR <code>EDDK 090850Z AUTO 09004KT 050V140 9999 OVC033 07/05 Q1019 NOSIG</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/haze-keflavik-off.jpg" alt="Mod off: Keflavík, drizzle and mist at 2 km"></td>
    <td><img src="Screenshots/haze-keflavik-on.jpg" alt="Mod on: Keflavík, drizzle and mist at 2 km"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Keflavík</b>, drizzle and mist at 2 km: the mist closes in as reported. MSFS shows blue sky and clouds beyond it.<br><sub>METAR <code>BIKF 261330Z 16003KT 2000 -DZ BR FEW002 BKN005 04/03 Q0983</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/haze-nouakchott-off.jpg" alt="Mod off: Nouakchott, 6 km in very dry air"></td>
    <td><img src="Screenshots/haze-nouakchott-on.jpg" alt="Mod on: Nouakchott, 6 km in very dry air"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Nouakchott</b>, 6 km in very dry air (the METAR has no weather code; the mod infers dust from the humidity): the haze closes in to the reported visibility. MSFS's view is clear to the horizon.<br><sub>METAR <code>GQNO 261400Z 12014KT 6000 NSC 41/07 Q1011 NOSIG</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/haze-mumbai-off.jpg" alt="Mod off: Mumbai, smoke at 4 km"></td>
    <td><img src="Screenshots/haze-mumbai-on.jpg" alt="Mod on: Mumbai, smoke at 4 km"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Mumbai</b>, smoke at 4 km in dry air: the haze takes the colour of smoke and closes in to the reported visibility. MSFS's haze is a pale blue-white.<br><sub>METAR <code>VABB 090800Z 11012KT 4000 FU NSC 35/08 Q1013 NOSIG</code></sub></td>
  </tr>
</table>

### Sky colours and low sun

<table>
  <tr>
    <th width="50%">Mod off (MSFS 2024)</th>
    <th width="50%">Mod on</th>
  </tr>
  <tr>
    <td><img src="Screenshots/sky-canberra-sunset-off.jpg" alt="Mod off: Canberra at sunset"></td>
    <td><img src="Screenshots/sky-canberra-sunset-on.jpg" alt="Mod on: Canberra at sunset"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Canberra</b> at sunset, the sun 2&deg; high: an orange band along the horizon, with the cumulus lit from below. MSFS's sunset is a paler yellow, with greyer clouds.<br><sub>METAR <code>YSCB 090800Z AUTO 29006KT 9999 // FEW079 17/04 Q1017</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/sky-bergen-off.jpg" alt="Mod off: Bergen in the low afternoon sun"></td>
    <td><img src="Screenshots/sky-bergen-on.jpg" alt="Mod on: Bergen in the low afternoon sun"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Bergen</b> in the low afternoon sun: broken cloud with blue sky between, and the sun bright on the fjord. MSFS shows a dark shower cloud.<br><sub>METAR <code>ENBR 261350Z 24009KT 180V280 9999 VCSH BKN040CB 10/03 Q0998 TEMPO 24010G20KT RMK WIND 1200FT 28020G31KT</code></sub></td>
  </tr>
</table>

### Cloud lighting

With the mod only: MSFS has neither a glory nor its strong silver lining.

<table>
  <tr>
    <td width="50%"><img src="Screenshots/glory-london.jpg" alt="The glory around the aircraft's shadow on the cloud tops, from the cabin window"></td>
    <td width="50%"><img src="Screenshots/cloud-lighting-london.jpg" alt="The cloud tops glowing toward the low sun, from the cockpit"></td>
  </tr>
  <tr>
    <td><b>The glory</b>, climbing out of London above the overcast: coloured rings around the aircraft's shadow on the cloud tops, seen from the cabin window.</td>
    <td><b>Toward the low sun</b>, over the same deck: the cloud tops glow with forward-scattered light, the sun 12&deg; high.</td>
  </tr>
  <tr>
    <td colspan="2"><sub>METAR <code>EGWU 261450Z 21010KT 6000 -DZ FEW005 OVC008 15/15 Q1006 TEMPO 9999 NSW</code></sub></td>
  </tr>
</table>

### Clouds

<table>
  <tr>
    <th width="50%">Mod off (MSFS 2024)</th>
    <th width="50%">Mod on</th>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-palanga-off.jpg" alt="Mod off: Palanga"></td>
    <td><img src="Screenshots/clouds-palanga-on.jpg" alt="Mod on: Palanga"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Palanga</b>: the broken layers and the CB the METAR reports, a dark deck with light under its edge. MSFS shows scattered cumulus.<br><sub>METAR <code>EYPA 261320Z 23008KT 170V280 9999 SCT019 BKN023 BKN029CB 12/08 Q1011</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-westman-islands-off.jpg" alt="Mod off: Westman Islands"></td>
    <td><img src="Screenshots/clouds-westman-islands-on.jpg" alt="Mod on: Westman Islands"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Westman Islands</b>: a field of altocumulus with blue gaps, as reported at 16,000 ft. MSFS draws heavy grey layers.<br><sub>METAR <code>BIVM 261400Z 36005KT 9999 FEW014 BKN160 03/00 Q0982</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-clermont-ferrand-off.jpg" alt="Mod off: Clermont-Ferrand"></td>
    <td><img src="Screenshots/clouds-clermont-ferrand-on.jpg" alt="Mod on: Clermont-Ferrand"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Clermont-Ferrand</b>, layered stratocumulus: smooth, flat bases with soft edges. MSFS's clouds are streaky grey.<br><sub>METAR <code>LFLC 261400Z AUTO 15003KT 090V230 9999 SCT029 BKN041 BKN047 16/09 Q1020 NOSIG</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-stavanger-off.jpg" alt="Mod off: above Stavanger"></td>
    <td><img src="Screenshots/clouds-stavanger-on.jpg" alt="Mod on: above Stavanger"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Above Stavanger</b>, on the deck the METAR reports, the sun 7&deg; high: firm, sunlit tops at varied heights. MSFS's tops are grey and see-through.<br><sub>METAR <code>ENZV 090820Z 08003KT 9999 -RA OVC040 07/04 Q1020 NOSIG</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-bordeaux-off.jpg" alt="Mod off: Bordeaux"></td>
    <td><img src="Screenshots/clouds-bordeaux-on.jpg" alt="Mod on: Bordeaux"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Bordeaux</b>: broken cumulus with blue sky between, as reported. MSFS closes it to a dark overcast.<br><sub>METAR <code>LFBD 261400Z AUTO VRB03KT 9999 BKN028 20/15 Q1019 NOSIG</code></sub></td>
  </tr>
  <tr>
    <td><img src="Screenshots/clouds-vigo-off.jpg" alt="Mod off: Vigo"></td>
    <td><img src="Screenshots/clouds-vigo-on.jpg" alt="Mod on: Vigo"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Vigo</b>: the broken layers the METAR reports, dark with blue sky between and a shower over the hills. MSFS's clouds are soft and brownish.<br><sub>METAR <code>LEVX 090830Z 19010KT 150V220 9999 FEW011 SCT025 BKN032 16/14 Q1004 NOSIG</code></sub></td>
  </tr>
</table>

### Fly-through clouds

With the mod only: in MSFS's own cloud the wing stays almost clear. Taken on 3
November 2026 with visibility inside clouds 40 m and structure 50 % (structure
ships at 10 %), solid clouds 0.5; Cloud density has since replaced both
visibility inside clouds and solid clouds.

<table>
  <tr>
    <td><img src="Screenshots/inside-cloud-minneapolis.jpg" alt="The engine and the wing fading into the cloud, from the cabin window"></td>
  </tr>
  <tr>
    <td><b>In the overcast</b> near Minneapolis, from the cabin window: the engine and the wing fade into the cloud a few metres out, in the cloud's own grey light.<br><sub>METAR <code>KMSP 031853Z 01009G21KT 5SM -RA BR OVC010 14/13 A2966 RMK AO2 RAB06 SLP043 P0001 T01390128</code></sub></td>
  </tr>
</table>

### Aircraft lights in cloud

With the mod only, at night: the aircraft's own lights in the fog and the
cloud (`C39`, which needs the sim's Raytraced Shadows). Taken on the night of
2 December 2026, in an A350 taking off from Munich.

<table>
  <tr>
    <td width="50%"><img src="Screenshots/lights-in-cloud-munich-cockpit.jpg" alt="The landing lights glowing in the fog over the runway's centre-line lights, from the cockpit"></td>
    <td width="50%"><img src="Screenshots/lights-in-cloud-munich-wing.jpg" alt="The wing and the engine in the dark cloud, the red navigation light glowing at the wingtip"></td>
  </tr>
  <tr>
    <td><b>Taking off in fog</b> at Munich: the landing lights fill the fog ahead with a soft glow over the runway's centre-line lights.</td>
    <td><b>In the cloud</b> two minutes later: the red navigation light glows in the droplets around the wingtip, and the cloud below the wing is lit softly by the aircraft's lights.</td>
  </tr>
  <tr>
    <td colspan="2"><sub>METAR <code>EDDM 022120Z AUTO 09005KT 060V130 1200 0900 R08L/1500D R08R/1000N BCFG OVC001 M02/M02 Q1033 BECMG 0700 FZFG</code></sub></td>
  </tr>
</table>

### Thunderstorms

Near Manaus in the late afternoon, with thunderstorms switched on (`C32`,
experimental, off by default). The other settings were those of 26 October
above, except solid clouds 0.5 and a 60 km anchoring radius.

<table>
  <tr>
    <th width="50%">Mod off (MSFS 2024)</th>
    <th width="50%">Mod on</th>
  </tr>
  <tr>
    <td><img src="Screenshots/thunderstorms-manaus-sunset-off.jpg" alt="Mod off: Manaus, toward the low sun"></td>
    <td><img src="Screenshots/thunderstorms-manaus-sunset-on.jpg" alt="Mod on: Manaus, toward the low sun"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Toward the low sun</b>: a towering cumulus where the METAR reports TCU, lit orange by the sun 5&deg; high in the haze. MSFS shows fair-weather cumulus.</td>
  </tr>
  <tr>
    <td><img src="Screenshots/thunderstorms-manaus-above-off.jpg" alt="Mod off: above the cumulus near Manaus"></td>
    <td><img src="Screenshots/thunderstorms-manaus-above-on.jpg" alt="Mod on: above the cumulus near Manaus"></td>
  </tr>
  <tr>
    <td colspan="2"><b>Above the cumulus</b>: the tower rises out of the few cumulus the METAR reports, lit from the side by the low sun. MSFS shows a denser field of small cumulus and no tower.</td>
  </tr>
  <tr>
    <td colspan="2"><sub>METAR <code>SBEG 292100Z 14005KT 9000 VCSH FEW030 FEW035TCU 32/24 Q1008</code></sub></td>
  </tr>
</table>

### On the EFB tablet

The AtmosphereMod app's pages, in its dark look ([The EFB app](#the-efb-app)).

<table>
  <tr>
    <td width="50%"><a href="Screenshots/efb-home.png"><img src="Screenshots/efb-home.png" alt="EFB app: Home"></a></td>
    <td width="50%"><a href="Screenshots/efb-sky-haze.png"><img src="Screenshots/efb-sky-haze.png" alt="EFB app: Sky &amp; Haze"></a></td>
  </tr>
  <tr>
    <td><b>Home</b>: the weather as the mod draws it, with the METAR's flight category, the add-on and the METAR link, and your presets.</td>
    <td><b>Sky &amp; Haze</b>: Mod Atmosphere, the haze from the METARs, the manual haze and the sky colours, with a setting's description open.</td>
  </tr>
  <tr>
    <td><a href="Screenshots/efb-clouds-page.png"><img src="Screenshots/efb-clouds-page.png" alt="EFB app: Clouds"></a></td>
    <td><a href="Screenshots/efb-presets-page.png"><img src="Screenshots/efb-presets-page.png" alt="EFB app: Presets"></a></td>
  </tr>
  <tr>
    <td><b>Clouds</b>: Mod Clouds, the clouds' light, their shape and the weather they follow.</td>
    <td><b>Presets</b>: save, load, share and import presets, and Community Presets.</td>
  </tr>
  <tr>
    <td><a href="Screenshots/efb-tools.png"><img src="Screenshots/efb-tools.png" alt="EFB app: Tools"></a></td>
    <td></td>
  </tr>
  <tr>
    <td><b>Tools</b>: the performance report, what's new, a bug report and the app's look.</td>
    <td></td>
  </tr>
</table>

## What it does

Ctrl+Shift+F9 switches between the mod and stock at any time, for comparison
(another key if you choose one: [Hotkeys](#hotkeys)).
The settings named below are in `tunables.ini` ([Settings](#settings)).

### Haze

What it can do:
- **A haze layer with a top.**
  - Most of the haze sits in the boundary layer, the lowest one or two
    kilometres. Its top has an adjustable height and sharpness (`T1`–`T3`).
  - From cruise altitude you see the haze dome over the ground and a sharp
    haze line on the horizon, with clear air above.
  - A thin haze in the free troposphere above it thins out with height
    (`T4`, `T5`).
- **Haze by particle type.**
  - Its colour: fine continental haze is slightly bluish, humid or maritime
    haze white, smoke and dust brownish (`T10`, with absorbing brown haze
    `T6`).
  - Its glare: the forward-scattering glow toward the sun (`T9`), plus a weak
    glow away from it (`T7`).
- **Haze from the weather** (`T13 = 1`). Each METAR station's report sets
  the haze around it:
  - the visibility;
  - the humidity, from the temperature and dew point;
  - weather codes such as mist (BR), haze (HZ), smoke (FU) and dust (DU).

  Together they set the amount of haze, the layer's top (above the station's
  elevation) and its type.
- **Haze from all the stations around** (`T15 = 1`, experimental). The mod
  keeps up to eight stations around the aircraft: the nearest, the ones
  ahead, beside and behind it, and the ones it has passed. Every part of the
  view gets the haze of the stations nearest to it, weighted by distance:
  - A hazy valley ahead looks hazier than the clear coast behind you.
  - Flying from one station's area to the next, the haze changes gradually.
    The whole view no longer switches at once when the nearest station
    changes.
  - A station's new report fades in over five minutes.
  - Stations whose METAR gives no visibility don't count for the haze, and a
    report hours older than the others (a station that stopped reporting) is
    ignored. A METAR gives only the day of the month, so each report is
    dated by the sim's clock: a station's report from last month isn't taken
    for a new one.
  - "10 km or more" (9999, CAVOK) next to a station reporting less is taken
    as just over 10 km. Far from such stations it's estimated from the air
    mass and humidity.

  With `T15 = 0`, the nearest METAR alone sets the haze everywhere, smoothed
  over about 30 seconds.
- **Haze strength** (`T16`). A setting under **Haze from METAR** on the app's
  Sky & Haze page, for when the reported haze looks too strong or too weak to
  you:
  - 100 % is what the reports say. 50 % makes the haze half as thick, so the
    visibility about doubles; 200 % makes it twice as thick.
  - It changes the amount of haze, not the layer's height or its colour.
  - It doesn't change the sim's own fog and mist.
- **The same haze everywhere.** It applies to:
  - the sky;
  - the terrain and buildings;
  - the clouds, where distant ones turn creamy as blue light is scattered
    out (`T11`);
  - reflections, and the sky light the clouds are lit with.

  At high altitude it also reaches distant low clouds beyond the sim's own
  range of about 357 km (`T12`).

What it can't do:
- **Fog and mist layers.** The sim draws low fog and mist as a separate
  system, which the mod leaves alone. In fog or very low visibility, most of
  what you see is still MSFS's own fog.
- **Detail between stations.** The haze changes only as much as the
  stations' reports do. It can't show a smog plume over one city that no
  station reports, or haze that stays in one valley.
- **The sun's light through the haze** is still worked out from the haze at
  the aircraft, wherever it shines. So is the haze colour of distant clouds.
- **Without METARs.** If the EFB app isn't installed, or the sim gives no
  METARs, the fixed values `T1`–`T6` are used.

### Sky colours

What it can do:
- **Sky colours fitted to the full spectrum** (`T8 = 1`):
  - The sim's sky model works in red, green and blue. It needs one value
    per colour for how strongly the air scatters sunlight (Rayleigh) and how
    strongly ozone absorbs it.
  - MSFS uses ARPC's values (`T8 = 0`), which average the measured spectra
    over each colour.
  - The mod's values are fitted so that the sim's model in three colours
    matches the same model computed at 95 wavelengths. That model uses the
    measured sunlight, air and 300 Dobson units of ozone, and is checked in
    clean and hazy air.
  - The difference shows at low sun and dusk. Ozone keeps the sky overhead
    blue as the sun sets, and a low sun is the right shade of orange.
  - Versions up to 0.3.0 used the textbook values of Bruneton and Hillaire
    here. Those turned dusk pink-purple and a low sun too orange.
- **Ozone by season and place** (`T14`):
  - The amount of ozone sets how blue the sky stays at dusk. It ranges from
    about 260 Dobson units in the tropics to about 440 in Arctic spring.
  - The mod takes it from a climatology of balloon and satellite
    measurements (Fortuin & Kelder, 1998, published by KNMI's TEMIS), at
    your aircraft's latitude and the sim's date.
  - `T14` can fix it instead (300 is the global average). It needs no
    internet connection and applies with `T8 = 1`.
- **A daylight white balance** (`C22`):
  - Sunlight is slightly warm on its own. MSFS uses its real colour, from
    the measured solar spectrum. Eyes and cameras adapt to that, but the sim
    shows it against a fixed white, so sunlit clouds look cream.
  - The white balance makes sunlight read as white, as you'd see it.
  - It shifts the sky, the clouds and the sunlit terrain alike.

What it can't do:
- The brightness and colour of the sun and moon themselves, the stars and the
  night-time light pollution stay the sim's.
- It doesn't change the sim's exposure or the image's overall colour grading.
- The ozone is a monthly average for your latitude. Day-to-day changes in
  the real amount, typically 10–15 %, aren't included.

### Cloud lighting

What it can do, inside MSFS's own cloud renderer:
- **Silver linings.** A sharper forward-scattering lobe (`C1`, `C2`) brightens
  cloud edges toward the sun. Inside a cloud, the sun becomes a bright glow.
- **Light bounced inside the clouds.** Cloud sides and interiors are brighter,
  as in real clouds lit by light scattered many times (`C3`–`C5`).
- **The "powder" effect.** With the sun behind you, thin edges look grey and
  dense cores white, which outlines each cloud turret (`C6`, `C7`).
- **A glory.** Coloured rings appear around your shadow on sunlit cloud tops,
  sized by the droplet size (`C9`–`C11`).
- **Your aircraft's shadow on the clouds** (`C12`):
  - with Raytraced Shadows off, it is taken from the sun's shadow map;
  - with them on, it is traced from the sim's ray-tracing scene;
  - its edges soften with distance, as the sun's disc blurs them.
- **Moonlit clouds.** At night the moon lights the clouds as the sun does by
  day: their sides, their shading and their bright edges. MSFS lights them by
  the moon only through the open sky above, so they look flat.
- **Aircraft lights in cloud** (`C39`, on by default):
  - in cloud or fog, your aircraft's exterior lights shine into the droplets
    around it, in their own colours: each beam shows as a soft column, a faint
    glow fills the cloud around you, and the airframe is lit softly through
    it;
  - the wings, engines and gear shade the beams, traced against the sim's
    ray-tracing scene, so it needs the sim's Raytraced Shadows;
  - it takes the place of the sim's light cones. Off, or without Raytraced
    Shadows, the sim's own light cones show and it costs nothing.
- **Airport lights in fog** (`C64`, on by default):
  - in fog and mist, each runway, taxiway and approach light gets a soft
    halo, as the droplets around a real light scatter it;
  - a lit airport fills the fog around it with a glow you can see from far
    off, from those lights and from the apron's floodlights, street lamps
    and signs;
  - it needs Mod Clouds. Off, the sim's own lights show and it costs
    nothing but a few steps in the lights' shaders.
- **Airport light brightness** (`C60`, Automatic by default):
  - Automatic sets the runway, taxiway and approach lights to a brightness
    step as a tower would, by day or night and the visibility (after the
    FAA's tables): low on a clear night, high in fog and by day in poor
    visibility;
  - or hold one of five steps, or keep the sim's own lights (MSFS default).
- **Crisper cloud edges** (`C8`, off by default).
- **Fix pixelated clouds issue** (`C46`, on by default):
  - MSFS works out one pixel in 16 of its clouds each frame and fills in the
    rest from earlier frames. Beyond a few kilometres it doesn't check those
    against the fresh pixels.
  - So a cloud that comes into view in the distance, from behind a nearer
    cloud or as you leave one, looks pixelated for a second or two.
  - The mod checks them, as MSFS does for nearer clouds.
- **Sun-facing cloud sides** (`C36`, off by default). Light on the sides of
  clouds that face the sun, worked out as real, thick cloud reflects it:
  - it fades out where another cloud shades the spot;
  - it takes the colour of the sim's sunlight, so it turns warm with a low
    sun;
  - it goes best with the powder effect (`C6`) at 0.

What it can't do:
- The clouds' shapes, their resolution and the way MSFS steps through them
  stay the sim's. The mod changes how they are lit.
- Rain shafts, rainbows, lightning and the light of cities on cloud bases at
  night are the sim's.

### Cloud forming (very experimental)

What it can do:
- **Cloud density** (`C47`, with `C17`):
  - MSFS's clouds are far thinner than real ones: their bases and edges are
    see-through, the sun glows through an overcast, and inside them you can
    see for hundreds of metres, so the wings never fade into the cloud. In
    real clouds you see about 20–150 m.
  - The mod gives each liquid cloud the density its water would give it. A
    cloud's water grows with height above its base; layered clouds keep more
    of it than cumulus, which mix with the dry air around them; and warm air
    gives more than cold, so on a cold day clouds are thinner (the
    temperature is the nearest METAR's).
  - `C47` sets how much of a cloud's outside stays as thin as the sim draws
    it. At 1 (the default) clouds are real right to their edges. Lower
    values leave a thicker outer layer at the sim's density, with the real
    density inside it: clouds look softer and small ones stay see-through,
    while a large cloud is still dense inside, so the wings fade there. At 0
    the layer is thickest, roughly 100–200 m: clouds look close to the sim's
    from outside, and only the middle of a large one is dense. Up to 3,
    clouds are denser than real.
  - A cloud has the same density and the same edges whether you see it
    from afar or fly through it: it keeps its shape as you come near, a thin
    cloud you can see through stays see-through, and in a dense one the
    wingtips fade away. Only what you see changes, not the light, so clouds
    get more solid without getting darker, and inside a bright cloud the
    mist is white, in a dark one grey.
  - A cloud gets solid over its outer 150 m (`C45`), so its edges stay soft
    instead of grainy. Near your aircraft the mod draws the clouds in finer
    steps, so skimming a cloud top doesn't break it into bands (MSFS draws
    its clouds at a reduced resolution, and in steps of 10–20 m near the
    aircraft).
  - Ice clouds (cirrus) stay thin, as real ones are (`C18`, `C19`).
  - City lights and other lights behind the clouds stay hidden by the denser
    clouds, as by the sim's own.
  - It starts at the reported cloud base. With live
    weather that's the nearest METAR's (within 50 km): its lowest layer, the
    vertical visibility of an obscured sky, or 5,000 ft when it reports none
    below that. With a weather preset or a weather engine such as Active Sky,
    it's the base of the lowest layer the sim was given. MSFS stores its
    clouds in height steps that are 80–110 m thick near the ground, so a low
    deck can start well below the reported base: under an overcast at 400 ft,
    some 30 m above the runway. Below the reported base clouds stay as MSFS
    draws them, so the visibility under the deck is the METAR's.
  - A hotkey can switch it to the sim's clouds for now, and on again: choose
    one on the app's Keys page ([Hotkeys](#hotkeys)).
  - **Turn off other in-cloud effects:** add-ons that simulate flying
    through clouds, such as TriTriSim GFX's wing fade effect or CloudSurf
    (flightsim.to), will most likely conflict with the mod's denser clouds.
    Turn them off; to keep theirs instead, the hotkey gives the sim's
    clouds until the next start.
  - **Coming from 0.9.0 or earlier:** Cloud density replaces Solid clouds
    (`C16`) and Visibility inside clouds (`C33`). Those gave a cloud two
    densities, one seen from afar and one around the aircraft, so a cloud
    changed its shape as you came near, and one you could see through from
    outside turned into thick fog once you were inside. Now a cloud has one
    density. No old value looks like a new one, so your settings and presets
    are carried over by a simple rule: Solid clouds at the sim's becomes
    Cloud density 0, anything else the default of 1. Visibility inside
    clouds has no successor: the fog inside a cloud follows from its
    density. Shared and imported presets from earlier versions are carried
    over the same way.
  - **Structure** (`C34`): the sim's clouds are almost even inside, so near
    your aircraft the mod adds patches of denser and thinner cloud, fixed to
    the ground, that come at you and pass by as you fly. Each patch is shaded
    by the cloud toward the sun, so thinner parts are brighter and denser
    ones darker, which is what makes them show. 0 gives an even cloud; 0.1
    by default.
- **Cloud types** (`C23`, live weather). Real clouds aren't all alike:
  cumulus have crisp edges and mix with the dry air around them, while
  stratiform clouds keep more of their water, spread it more evenly, and have
  softer edges.
  - MSFS's weather has no cloud types, so the mod infers them from each
    layer's height, depth and cover. Thin broken or overcast decks become
    stratocumulus, stratus, altocumulus or altostratus. A few scattered
    clouds below about 500–750 m above the ground are stratus fractus, the
    ragged scraps of a low deck, and are drawn like stratus. Other scattered
    low clouds and deep clouds stay cumulus, and cirrus keeps its own look.
  - Each stratiform type gets the density its water gives it and the sim's
    soft edges: stratocumulus and stratus about a third denser than cumulus
    of the same depth, altocumulus a little denser, altostratus a little
    thinner. Stratus and stratocumulus decks stay grey and solid from below,
    as real ones are. Altocumulus, and altostratus even more, also get a
    softer base, so a thin altostratus is a veil the sun can shine through.
    Cumulus gets crisp edges.
  - Each type has its own shape. Altocumulus breaks up into smaller, finer
    cloudlets, and stratocumulus into rows. The sim's own stratiform layers
    become flat-topped decks, as the METAR-described ones do; stratus and
    altostratus also get smoother. Deck tops are lumpy rather than cut off at
    one altitude.
  - `C23 = 0` draws every cloud like cumulus again.
- **Translucent high clouds** (`C18`, `C19`). Cirrus and thin mid-level
  sheets keep a translucent, soft look; `C19` makes cirrus more visible.
- **Flat cloud bases** (`C28`–`C31`):
  - MSFS roughens every cloud surface with the same round puffs, 100 to 250 m
    across, which look like popcorn under solid cloud bases.
  - The mod fades them out toward each cloud's base, so bases are flat and
    tops keep their billows.
  - Optionally it adds finer billows on the tops (`C30`, off by default). They
    switch off the rising air of varied cloud tops (below).
- **Varied cloud tops** (`C37`, on by default, `tunables.ini` only):
  - MSFS's weather gives a whole region one cloud layer, and every cloud in it
    ends at the same height, so the layer looks cut off flat, like a slice of
    cake.
  - Real air doesn't rise the same everywhere. The mod gives each place its
    own lift: where the air rises more, clouds grow taller, by up to about
    2.5 km, and tops round off instead of ending in a flat cut.
  - Flat decks, and the clouds above them, keep their flat tops.
  - It shapes the clouds where the sim builds them, so their shadows match.
  - `C37 = 1` keeps only the rounded tops, and `C37 = 0` gives the sim's own.
- **METAR anchoring** (`C20`, `C21`, live weather). Near weather stations, the
  sim's clouds are pulled toward the layers the METARs report:
  - **What follows the report:** the cover (FEW, SCT, BKN, OVC), the base
    height, and a cloud type:
    - stratus and stratocumulus decks;
    - cumulus;
    - altocumulus and altostratus;
    - cirrus;
    - CB and TCU, as a base layer with isolated towers.
  - **Several stations at once:** up to 8 stations are blended by distance,
    and stations ahead of you are looked up before you get there.
  - **Gradual changes:** a new station fades in over 3 minutes, and a new
    report crossfades over 5 minutes. After a jump (a new flight, a
    teleport, or a change of the sim's time) the new weather applies at once
    instead.
- **Thunderstorms** (`C32`, live weather, experimental, off by default). MSFS's
  live weather has no thunderstorm clouds: its heaviest rain falls from the
  same flat-topped deck as the drier cloud around it. With this on, the mod
  grows cumulonimbus where something shows a storm:
  - **Where:** only near a METAR station that reports thunder (TS, VCTS) or a
    CB or TCU layer, or under very heavy rain in the sim's weather (40 mm/h
    and more, smaller storms). Elsewhere there are none.
  - **What:** towers from the cloud base up toward the tropopause, leaning
    with the wind, with an overshooting top, flanking turrets, a wall cloud and
    an anvil of thin ice spreading downwind, frayed by the sim's own cirrus.
  - **Five types:** single cells, sheared storms, multicells, supercells and
    storms embedded in a cloud deck, chosen by the wind, how strongly the
    reports show a storm, and the cell's size. Supercells need reported
    thunder, strong wind and a big cell, so they are rare.
  - **A life cycle:** each storm lives 45–80 minutes. It grows from towering
    cumulus, matures and dissipates, and the next one forms elsewhere. Most
    are small; the biggest are the rarest.
  - **Lit like real towers:** MSFS darkens a cloud by everything above it, which
    would leave a tall tower grey at any sun angle. The mod gives the towers'
    sides the sky light they would get in the open.

What it can't do:
- **Cloud type and depth aren't reported.** A METAR gives only each layer's
  cover and base. Type and depth are inferred from the height, the cover, the
  temperature and dew point and the time of day. So the clouds near a station
  match its report, not necessarily the real sky.
- **Only what a METAR can see.** Above about 12,000 ft over the station (5,000
  ft with CAVOK or NSC, or the top of an overcast), the sim's own clouds stay.
  Far from any station, the sim's own weather shows.
- **Less rain near stations.** MSFS makes its rain, and the weather radar's
  picture, from the clouds it has. Where the anchoring gives thinner cloud
  than the sim had, the rain and the radar thin out with it, even when the
  report has rain or a thunderstorm. With **Clouds follow the METARs** at 0
  on the app's Clouds page (`C20 = 0`), the sim's rain is back.
- **Live weather only.** Weather presets and third-party weather engines (such
  as Active Sky) keep their own cloud layers.
- **Experimental.** Shapes and transitions can look wrong in some weather.
  `C20 = 0` switches the anchoring off.
- **Thunderstorms are visual only.** The aircraft doesn't feel them (no
  turbulence, updrafts or downdrafts), there is no lightning of their own, and
  the weather radar doesn't show them. Over oceans and remote areas
  without stations they form only under very heavy rain.

### METAR passing

**Why it's needed.** MSFS 2024 makes the METARs of its live weather available
only to JavaScript running inside the sim, through the SDK's facility loader.
SimConnect's weather observation functions return errors in MSFS 2024, so an
add-on outside the sim can't read them directly.

**What the EFB app does.**
- The app is called "AtmosphereMod" and is installed into your Community
  folder.
- It runs in the background on every aircraft's tablet (EFB) from the start
  of the flight. You don't need to open it for the METARs; opening it shows
  how the weather is drawn, the mod's status and its settings
  ([The EFB app](#the-efb-app)).
- When the add-on asks, it fetches a METAR from the sim and sends it to the
  add-on over the sim's CommBus, through SimConnect.
- At most once a day it asks GitHub for the version of the mod's latest
  release, so its Home page can tell you when a newer one is out. That request
  is all ([Privacy](#privacy)).

**Which METARs.**
- Every minute: the METAR nearest the aircraft, for the haze and the clouds.
- Every 15 seconds, in turn: one more, nearest a point around the aircraft
  (50 and 110 km ahead, 60 km to either side, 80 km behind to either side and
  70 km behind). The cloud anchoring then knows the stations ahead, and the
  haze has stations all around.
- For each new station, the add-on asks SimConnect for the station's position
  and elevation.
- After a jump (a new flight, a teleport) or a change of the sim's time (live
  weather to historical and back), all of them at once, 1 s apart, and the new
  weather applies at once: the stations, their clouds and the haze, without the
  usual fades.

**Historical weather.** The sim gives the METARs of its own time, so the haze
and the clouds follow historical weather too. Each report is dated by the
sim's clock (a METAR gives only the day of the month). When the sim's time is
changed in flight, by more than an hour either way, the mod starts over with
the METARs of the new time, and reports of the old time that still come in are
ignored.

These are the sim's own METARs, describing the same weather MSFS renders. No
outside weather service is involved. Everything the add-on does with them is
logged in `%LOCALAPPDATA%\AtmosphereMod\logs\weather.log`.

**With Active Sky.** When Active Sky feeds the sim, the weather MSFS renders
is Active Sky's, not the sim's live weather. Once a minute the add-on asks
Active Sky's local API (`localhost:19285`, served while it runs) for its
mode. Active Sky counts as feeding the sim when the time it names is the
sim's, or keeps moving: while it isn't connected, that time stays at its last
session. While it feeds the sim, the add-on replaces each METAR from the EFB
app with Active Sky's depicted METAR for the same station. A station Active
Sky has no METAR for is skipped. When Active Sky disconnects or closes, the
add-on goes back to the sim's METARs. The log notes each switch and marks the
depicted METARs `Active Sky:`. Active Sky's weather comes into MSFS as
injected weather, so its METARs drive the haze, and the cloud anchoring stays
off (see above). In Active Sky's passive mode, it injects nothing and MSFS
shows its own live weather, so the add-on keeps the sim's METARs and the
cloud anchoring.

**What it can't do.**
- Without the EFB app, the haze uses fixed values and the cloud anchoring
  stays off.
- Where stations are far apart (over oceans, in remote areas), the anchoring
  is coarse.

## Requirements

- Microsoft Flight Simulator 2024 on PC (MS Store / Xbox app or Steam),
  running DirectX 12.
- [ReShade](https://reshade.me) **6.8 or newer, the build "with full add-on
  support"**, installed for `FlightSimulator2024.exe`. The standard ReShade
  build only loads approved add-ons. ReShade 6.9.0 came out on 13 December
  2026; I haven't tested it yet and don't expect problems with it.
- Windows 10 or 11 and a DirectX 12 graphics card.
- Nothing else to download: the installer brings its own Python and
  Microsoft's DirectX Shader Compiler.
- For the METAR features and the settings on the EFB tablet: the included EFB
  app (installed into your Community folder). It runs in the background in any
  aircraft and passes the sim's own METARs to the add-on.

### Tested systems

So far the mod has been tested on one PC only:

| | |
|---|---|
| Graphics card | NVIDIA GeForce RTX 5080, driver 617.14 |
| CPU | AMD Ryzen 9 7900X3D |
| Windows | Windows 11 Home |
| Sim | MSFS 2024 1.9.18.0, MS Store version, DirectX 12 |
| ReShade | 6.8.0 with full add-on support |

Nothing is known yet about other systems. If you try it, please report how it
went, whether it works or not, on the
[issues page](https://github.com/tomwhoca/AtmosphereMod/issues). For how fast
it runs, the EFB app's [performance report](#performance-report) measures it and sends
the result with your system's details. Include your
graphics card and driver version, Windows version, and whether you run the MS
Store or Steam version. Systems that have been reported will be added here.

## Installation

1. Install ReShade with full add-on support for MSFS 2024, and start the sim
   once with it.
2. Download the latest `AtmosphereMod-<version>.zip` from the
   [Releases page](https://github.com/tomwhoca/AtmosphereMod/releases).
   Close the sim, unzip it anywhere (not into the Community folder), and
   double-click **`Install AtmosphereMod.cmd`**. The installer:
   - finds your MSFS 2024 installation, ReShade next to it, and your
     Community folder (it shows what it found and asks before changing
     anything). If it can't find the sim, it asks for its folder: the one
     with `FlightSimulator2024.exe`, where you installed ReShade (you can
     also drag `FlightSimulator2024.exe` into the installer's window). If it
     can't find your Community folder, it asks for that too;
   - extracts the sim's shaders from **your own copy of the game** and patches
     them on your PC, on up to four CPU cores at once, in a work folder it
     deletes afterwards (the mod contains none of the game's files). This takes
     a few minutes;
   - puts the patched shaders and `tunables.ini` into
     `%LOCALAPPDATA%\AtmosphereMod`;
   - installs the add-on next to ReShade, the EFB app into your Community
     folder, and an `[ATMOSPHEREMOD]` section into `ReShade.ini` (after making
     a backup, `ReShade.ini.atmospheremod.bak`).
3. Start the sim.

Windows may warn you before running the `.cmd` files, because they were
downloaded from the internet and aren't signed:
- "Windows protected your PC": click **More info**, then **Run anyway**;
- "The publisher could not be verified": click **Run**.

To avoid the warnings, right-click the zip before unzipping it, choose
**Properties**, tick **Unblock** and click **OK**. Only do this with a release
downloaded from the
[AtmosphereMod GitHub page](https://github.com/tomwhoca/AtmosphereMod/releases)
or its flightsim.to page.

The game's own files stay untouched: the add-on swaps shaders in memory as the
sim creates them. The installer's log is in
`%LOCALAPPDATA%\AtmosphereMod\logs\install.log`.

While it patches, the installer keeps several CPU cores fully busy for a few
minutes. One user's overclocked PC froze under that load. If your PC freezes or
restarts during the install, start it again and run the installer again: it
notices that the last run didn't finish and patches on one core from then on.
That takes longer, but it's the lightest load. (To let it use several cores
again, delete `patch on one core.txt` in `%LOCALAPPDATA%\AtmosphereMod`.) To use
one core from the start, run `Install AtmosphereMod.cmd --one-core` from
Command Prompt, in the folder you unzipped.

### After a sim update

Run the installer again. It patches the updated shaders and keeps your
`tunables.ini`, adding any settings that are new in this version. Shaders
that the update changed in ways the patcher doesn't recognise are skipped and
listed. Those parts simply fall back to the sim's own shaders, so an update
can't break the sim.

### With OptiShade

OptiShade 1.0's Components page installs AtmosphereMod for you: it fetches
the release from this repository's
[releases](https://github.com/tomwhoca/AtmosphereMod/releases) and runs the
same installer. With an older OptiShade, run `Install AtmosphereMod.cmd` as
usual, also for each update.

[OptiShade](https://github.com/GamingWithGravy/OptiShade) brings its own
ReShade: a `ReShade64.dll` that OptiShade's own `dxgi.dll` or `winmm.dll`
loads. The installer accepts that ReShade too.

**Tested here** (November 2026, RTX 5080, MS Store version): OptiShade 0.21.6
(its ReShade 6.8.0.73) and OptiShade 1.0 (ReShade 6.8.0.1240). The add-on
loads, and the EFB app and its performance report work.
Performance reports from users with OptiShade 1.0 show the mod running too.

**Users have reported it working:**
- OptiShade 0.21.4 Stable (its ReShade 6.8.0.73), on an RTX 5070 Ti with the
  MS Store version: the add-on loaded, the EFB app showed the METARs,
  Ctrl+Shift+F9 switched the mod, and OptiShade's own effects kept working;
- OptiShade 0.21.5 beta with the Steam version and AtmosphereMod 0.5.1: the
  EFB app's settings and the hotkeys all working;
- OptiShade 0.21.2 with AtmosphereMod 0.5.1, with the user's OptiShade
  presets.

If you use OptiShade, please report how it went on the
[issues page](https://github.com/tomwhoca/AtmosphereMod/issues), whether it
works or not:
- Run `Install AtmosphereMod.cmd` as usual. It tells you when it has found
  ReShade loaded by another program.
- Keep one ReShade. Installing ReShade's own on top would replace OptiShade's
  `dxgi.dll`, or, next to its `winmm.dll`, could load ReShade twice. The
  installer warns when it finds ReShade's own `dxgi.dll` and a
  `ReShade64.dll`.
- After starting the sim, `ReShade.log` should have the line
  `Registered add-on "AtmosphereMod"`. If it doesn't, see
  [Troubleshooting](#troubleshooting): OptiShade's ReShade, like any other,
  needs to be 6.8 or newer with full add-on support.
- OptiShade's image effects are a filter over the finished picture, so they
  also recolour the haze and sky the mod draws. Switch them off to see the
  mod on its own.

### With RenoDX

The [RenoDX HDR mod for MSFS 2024](https://www.nexusmods.com/microsoftflightsimulator2024/mods/26)
stops working next to AtmosphereMod: its shader replacements fail, with
`Params not created` in `ReShade.log`. Both mods add inputs to the sim's shaders
under the same label (register space 50). If you use RenoDX, install
AtmosphereMod with a parameter that moves its inputs to another label: run
`Install AtmosphereMod.cmd --renodx` from Command Prompt, in the folder you
unzipped.

- If you don't use RenoDX, you don't need this.
- Installing again keeps it, so updates need no parameter. To go back, run
  `Install AtmosphereMod.cmd --no-renodx`.
- It sets `RegisterSpace` in `ReShade.ini`. Don't change that line by hand: the
  shaders have to be patched with the same value, or they stay stock.
- A user reported that moving the label makes both mods work, on version 0.5.1.
  I haven't tried it with RenoDX myself.

## Using it

### The EFB app

The mod's app, **AtmosphereMod**, is on your EFB tablet. It runs in the
background from the start of every flight, passing the sim's METARs to the
add-on ([METAR passing](#metar-passing)). Open it to see how the weather is
drawn and to change the mod's settings. Its pages are **Home**,
**Sky & Haze**, **Clouds**, **Presets**, **Keys** and **Tools**.

- **The mod's switch**, at the top right, switches between the mod and stock,
  as Ctrl+Shift+F9 does.
- **The preset**, beside each page's title, is the one your settings come
  from. Once you change a setting it says **Unsaved**: **Save** writes your
  changes into that preset, and **Undo** (two taps) goes back to it. With no
  preset active, **Save as …** takes you to the Presets page.
- **Appearance**, on the Tools page: **Auto** is light by day in the sim, and
  dark at dawn, dusk and night, when a bright tablet would dazzle you. Or
  always **Dark** or **Light**.
- After an update, **What's New** opens once with the new version's changes.
  When a newer release is out, Home's **Add-on** tile says so and links to it.

**Home** shows the mod at a glance:
- **Weather Now**: the weather as the mod draws it. First the visibility: the
  reported one, with the haze that the METARs make (its kind and the
  humidity). Where the report is open-ended ("10 km or more"), the haze's own
  estimate of how far you can see takes its place. Then the reported clouds
  and how they're drawn (anchored to the reports near stations, or the sim's
  own), the wind, temperature, pressure and weather, and the METAR itself.
- **Flight category**: a scale from **LIFR** to **VFR** marks the METAR's,
  in its usual colour (LIFR magenta, IFR red, MVFR blue, VFR green). The
  worse of the ceiling (the lowest broken or overcast layer) and the
  visibility decides: LIFR below 500 ft or 1 mile, IFR below 1,000 ft or
  3 miles, MVFR up to 3,000 ft or 5 miles, VFR above. The scale fills up to
  where the weather is, from zero visibility (0 %) to CAVOK (100 %).
- **Add-on**: **Connected**, with its version. If the add-on in the sim
  doesn't answer within 20 seconds, the tile turns red and says
  **No answer**; its **Troubleshooting** button opens
  [that section](#the-efb-app-says-no-answer).
- **METAR Link**: **Live** while the app passes METARs on, **Failed** in red,
  with the reason, when it can't. While Active Sky feeds the sim, it says
  **Pulling live METARs from Active Sky**
  ([With Active Sky](#metar-passing)).
- **Presets**: tap one to load it. **Manage presets** and
  **Community Presets** open the Presets page.
- **Performance**: the [Performance Guide](docs/performance.md), how the mod
  affects your sim's performance, with an analysis of the performance reports
  you've sent. **Read the guide** opens it on the tablet, **Open in browser**
  on GitHub.
- **About This Mod**, with **Buy me a coffee** and **PayPal**.

### Settings

The **Sky & Haze** and **Clouds** pages hold the main settings. Each page
starts with its main switch, **Mod Atmosphere** or **Mod Clouds**, which turns
that part of the mod on or off; the settings follow in sections. Changes apply
at once and are saved to `tunables.ini`.

- A **value bar** shows a setting's value: drag or tap along it, or step it
  with − and + (hold them down to keep going).
- **ⓘ** beside a setting's name opens its description below the row: what
  happens in reality (for the settings modelled on it), and what the setting
  does.
- **↺** beside it puts the default back. It shows only while the setting
  differs from its default.
- A greyed setting says why it has no effect now: its main switch is off, for
  example, or the METARs set it. While the haze comes from the METARs, the
  **Manual Haze** settings show the METAR's values, and **Haze strength**
  scales the haze (100 % is as reported).
- **Thunderstorms** carries a lab mark: it's a highly experimental feature.
- **Reset this page**, at the bottom, puts the page's settings back to the
  defaults. On the Tools page, **Reset all settings** does it for every
  setting, and **Reload tunables.ini** reads the file again after you've
  edited it, as Ctrl+Shift+F10 does.

Every setting, including the ones the app doesn't show, is in `tunables.ini`,
where each one is explained; edits there take effect with Ctrl+Shift+F10. The
ones you're most likely to touch:

| Setting | What it does |
|---|---|
| `T0` | atmosphere: 0 = stock, 1 = the mod |
| `T13` | haze from the sim's METARs (1), or the fixed values `T1`–`T6` (0) |
| `T3`, `T4` | haze in the boundary layer and above it (when `T13` = 0) |
| `T8` | sky colours: 0 = the sim's (ARPC), 1 = fitted to the full spectrum |
| `T14` | ozone in Dobson units: 0 = by season and latitude, or a fixed amount |
| `T15` | haze from all the stations around (1), or from the nearest METAR only (0) |
| `T16` | haze strength with `T13` = 1: 1 = as reported, 0.5 half as thick, up to 2 |
| `C22` | daylight white balance (0 = off, 1 = on) |
| `C0` | cloud lighting: 0 = stock, 1 = the mod |
| `C1`, `C2` | silver lining: how tight around the sun, how strong |
| `C9` | glory strength (0 = off) |
| `C12` | darkness of your aircraft's shadow on the clouds (0 = off) |
| `C36` | sun-facing cloud sides (0 = off, up to 1); best with `C6`, the powder effect, at 0 |
| `C37` | varied cloud tops: 2 = by rising air (default), 1 = rounded tops only, 0 = the sim's |
| `C47`, `C17` | cloud density (1 = real clouds, 0 = the sim's) and how solid the bases are |
| `C45` | soft cloud edges: the depth (m) over which a cloud gets solid, 0 = solid to the edge |
| `C46` | fix pixelated clouds issue: distant clouds as they come into view (1 = on, 0 = the sim's) |
| `C34` | structure inside clouds near your aircraft (0 = even) |
| `C39` | aircraft lights in cloud: 1 = the mod's (needs Raytraced Shadows), 0 = the sim's light cones |
| `C64` | airport lights in fog: their halos and their glow in the fog (1 = on, 0 = the sim's lights) |
| `C60` | airport light brightness: 0 = MSFS default, 1 = automatic, 2 to 6 = the steps 1 to 5 held |
| `C19` | thickness of high, icy clouds (cirrus) |
| `C20`, `C21` | METAR anchoring: strength (0 = off) and each station's radius (km) |
| `C23` | cloud types: 0 = every cloud like cumulus, 1 = softer stratiform decks |
| `C28` | smooth, flat cloud bases (0 = the sim's puffs) |
| `C32` | thunderstorms (experimental): 0 = off, 1 = on |

### Presets

A preset is all your settings under a name: every value in `tunables.ini`,
also the ones the app doesn't show. On the **Presets** page:
- **Save Your Settings**: type a name and tap **Save**. A name that's taken
  asks for a second tap before it replaces that preset.
- **Your Presets** lists them, with **Load**, **Share**
  ([Community Presets](#community-presets)) and **Delete** (two taps).
  Loading while your settings aren't saved also takes a second tap, as your
  changes would be lost.
- **Default** is the mod's own settings, renewed at every install. It can be
  loaded but not replaced or deleted.
- **Import from a file** opens a Windows file window in front of the sim
  (Downloads at first): pick a preset someone shared, and it's added to the
  list under its file's name, never over one of yours. In VR, the window is on
  your desktop monitor.
- A preset without some settings (one saved with an older version of the mod)
  says so. Loading it asks whether to fill them in with the mod's defaults or
  with your current values; they're added to the preset, so it asks only once.
- Presets are in `%LOCALAPPDATA%\AtmosphereMod\presets`, one `.ini` file each,
  in the same format as `tunables.ini`. Installing again keeps your own presets
  and `tunables.ini`, and adds a new version's new settings to them.

### Community Presets

Presets other pilots share, at the end of the Presets page (Home's
**Community Presets** button takes you there).

- **Browse** them ten at a time. The icons in the heading search names,
  authors and descriptions, sort the list (**Newest**, **Most added**, **A–Z**)
  and choose versions. **Compatible versions** comes first: presets made with
  a version that has the same settings as yours. Presets from other versions
  are marked. One that lacks some of your settings gets the mod's defaults for
  them when you add it, and settings your version doesn't know are left out.
- Each preset shows its author, the version it was made with, how often it was
  added, and **What it changes in your settings** (folded).
- **Add to my presets** puts it into Your Presets (with a number if the name
  is taken); load it from there.
- **Share** one of yours from Your Presets: give it a name, your name or a
  username as the author (required), and a short description if you like. It's
  public at once. Up to five shares a day. A preset saved before some settings
  existed has to be loaded once first, so it has them all.
- **Update or unshare** it later, from the PC you shared it from. Your Presets
  marks it **SHARED**, and the list marks it **YOURS**, with **Update** and
  **Unshare**. Sharing that preset again offers to update the shared one
  instead; it keeps its place in the list and how often it was added. Another
  PC can't change it ([Privacy](#privacy)).

#### Rules for sharing

By sharing a preset, you agree to these rules:

- **It's public.** Its name, the author, the description and its settings are
  there for anyone to see and add.
- **Share your own work.** If your preset builds on someone else's, say so in
  the description. Don't use another creator's name or brand as your own.
- **Keep it friendly.** No insults, slurs, hate, sexual content or
  advertising in names, authors and descriptions, and no links. The server
  refuses some words outright.
- **I look after the list.** I check the shared presets regularly. I may
  edit, hide or remove any preset, or merge a copy into its original, without
  notice.
- **Breaking the rules** can mean you can't share presets any more.

See something that doesn't belong there? Open an issue on the
[issues page](https://github.com/tomwhoca/AtmosphereMod/issues).

### Hotkeys

The mod's keys in the sim, unless you change them on the app's **Keys** page:

| Key | Action |
|---|---|
| Ctrl+Shift+F9 | switch between the mod and stock |
| Ctrl+Shift+F10 | reload the settings (`tunables.ini`) and shaders, without restarting |
| Ctrl+Shift+F11 | write a diagnostic capture (useful for bug reports) |
| Ctrl+Shift+F12 | log the GPU time of each draw (for performance questions) |
| none | switch Cloud density to the sim's clouds for now, and on again |

On the app's **Keys** page, tap **Change** next to an action, then press the
new keys in the sim within 15 seconds: F1 to F12 with any of Ctrl, Shift and
Alt, or a letter or digit with Ctrl or Alt. **Clear** leaves the action
without a key, and **Default** puts back the one above. The keys are kept in
`%LOCALAPPDATA%\AtmosphereMod\hotkeys.ini`, which installing again keeps; they
aren't part of presets.

The Cloud density key is for when a cloud near you looks wrong: it switches
[Cloud density](#cloud-forming-very-experimental) to the sim's clouds without
changing your setting. It's on again with the same key, with **Switch it on**
at the top of the app, or at the next start.

If another ReShade add-on uses the same keys, pressing them does both. Glass
Cockpit DLSS Fix (one of OptiShade's components) uses Ctrl+Shift+F9 and
Ctrl+Shift+F11 by default, for its overlay and a green tint on the screens.
While it's loaded, the Keys page tells you where its keys are the mod's.
Give one of the two other keys: on this page, or in that add-on's own tab in
the ReShade overlay.

### Performance report

The **Performance Report** tile on the Tools page measures what the mod costs
on your PC and, if you want, sends me the result, so I can see which systems
it runs well on and which it doesn't:
1. Find a view with clouds (most of the mod's cost is in them) and hold it
   still: pause the sim or slew. Keep other windows off the sim meanwhile.
2. Tap **Open** on the tile, then **Start**. For about 36 seconds the mod
   switches itself on, off and on again while the add-on times the frames:
   the frame rate, and how long the GPU works on each frame. **Stop**, the
   mod's on/off key (Ctrl+Shift+F9) or the app's own switch stops it;
   afterwards the mod is as it was.
3. The app shows the result: the frame rate and the GPU's time per frame, with
   and without the mod. Where the frame rate is capped (V-Sync, a 60 Hz
   screen, a frame limit, frame generation), it comes out the same both ways,
   and the GPU time shows the cost. It also counts how many of the mod's
   shaders ran: if none did, the mod isn't working on your PC, and the app
   says so. Then it shows everything that would be sent: the graphics
   card, driver, CPU, memory and Windows version, the sim's version (MS Store
   or Steam, and its version number, such as 1.9.24.0), its own graphics
   settings (from its `UserCfg.opt`: anti-aliasing and upscaling, frame
   generation, render scaling, cloud quality, ray-traced shadows), how ReShade
   is loaded and which other add-ons and effects run, the mod's settings that
   differ from the defaults, the METAR and your altitude. Add how the mod runs
   for you and, if you like, your username on GitHub or flightsim.to (if I
   asked you for a report, that's how I find yours), and tap **Send**.
   Nothing is sent before.

What the reports show so far, and how the mod affects your sim's performance:
the [Performance Guide](docs/performance.md), also on Home in the app.

What's sent, and where: [Privacy](#privacy).

## Privacy

The mod works on your PC. It goes online only for these, and this is what goes
where:

- **Update check.** At most once a day, the EFB app asks GitHub's API for the
  version of the mod's latest release. Nothing else is sent.
- **Community Presets.** The list comes from the mod's own small server, a
  Cloudflare Worker (`atmospheremod-presets.tomwhoca.workers.dev`). Browsing
  sends nothing but the requests. Sharing or updating a preset sends what's
  published: its name, the author and description you type, its settings
  (haze, sky and clouds) and the mod's version. Adding a preset counts that it
  was added, nothing more.
  - Cloudflare sees your IP address, as any website's host does. The server
    doesn't store it or log requests. For the limit on shares a day, it keeps
    a keyed hash of your address and the day, which can't be turned back into
    the address or matched across days.
  - Sharing gives your PC a key to update or unshare that preset later. The
    app keeps it with its own data in the sim; the server keeps only a hash of
    it. On another PC, or if the sim's stored data is lost, the key is gone,
    and that preset can't be changed from the app any more.
  - Sharing or updating also sends a random ID the app makes once for your
    installation and keeps with its data in the sim (through the mod's updates).
    The server keeps only a hash of it with your presets, so someone who breaks
    the [Rules for sharing](#rules-for-sharing) can be stopped from sharing. It
    says nothing about you or your PC.
- **Performance report.** Only when you tap **Send**. The report goes to a
  Google Sheet I keep for these reports, through a small Google Apps Script
  ([tools/perf_report_sheet.gs](tools/perf_report_sheet.gs)). Google gets your
  IP address with it, as any website does, but the script can't see it and the
  sheet doesn't keep it. Apart from the username you type, the report has no
  names or file paths.
- **Links.** **Report a Bug**, **Troubleshooting**, the release link and the
  donation buttons open your PC's browser; the app itself sends nothing.

The logs in `%LOCALAPPDATA%\AtmosphereMod\logs` stay on your PC unless you
attach them to a report yourself.

## Uninstalling

Close the sim and double-click **`Uninstall AtmosphereMod.cmd`**. It removes the
add-on, the EFB app and the `[ATMOSPHEREMOD]` section from `ReShade.ini`, and
asks before deleting `%LOCALAPPDATA%\AtmosphereMod` (the patched shaders, logs,
your `tunables.ini` and presets). ReShade itself stays installed.

## Troubleshooting

Most problems come from ReShade not loading the add-on. The logs that tell:
- `ReShade.log`, in the folder with `FlightSimulator2024.exe`;
- `weather.log` and `install.log`, in `%LOCALAPPDATA%\AtmosphereMod\logs`.
  `weather.log` keeps adding to its end, so the last session is at the bottom.

### The installer can't delete a folder

Updating removes the old EFB app from your Community folder first, and
uninstalling removes it too. If Windows refuses ("Access is denied"), the
installer clears read-only marks and tries again. If it still can't, it names
the folder: close the sim and any window showing that folder (an Explorer
window, an add-on manager), or delete the folder yourself, then run the
installer again.

### "There were errors loading some add-ons"

ReShade shows this at the top of the screen when an add-on didn't load.
Search `ReShade.log` for `add-on` to see which one and why:

| Line in `ReShade.log` | Fix |
|---|---|
| `Skipped loading add-on … because this build of ReShade has only limited add-on functionality` | This is the standard ReShade build: a ReShade update or another mod's installer may have replaced yours. Install ReShade **with full add-on support** over it, then run `Install AtmosphereMod.cmd` again. |
| `Searching for add-ons (*.addon, *.addon64) in '…'` names a folder other than the sim's | `AddonPath` under `[ADDON]` in `ReShade.ini` sends ReShade to that folder, as another mod's setup may do, and it looks nowhere else. From 0.6.1 the installer also puts the add-on there. Before that, copy `AtmosphereMod.addon64` there yourself, or remove the `AddonPath` line if nothing else needs it. |
| `Failed to load add-on … with error code …` | Windows couldn't load the file. Security software may have blocked or removed it: check Windows Security's protection history, allow `AtmosphereMod.addon64`, and run the installer again. With error code 126, also repair the Microsoft Visual C++ 2015–2022 Redistributable (x64). |
| `Failed to register add-on, because the requested API version … is not supported` | ReShade is older than 6.8: update it. |
| `Failed to register add-on, because another one with the same name ("AtmosphereMod") was already registered` | ReShade found two copies of the add-on. Keep only the one next to `FlightSimulator2024.exe`. |

If the add-on named in these lines isn't `AtmosphereMod`, it's another ReShade
add-on, not this mod.

Harmless lines that show up in most logs: `Skipping device because the driver
type is 'D3D_DRIVER_TYPE_WARP' …` and `Skipping swap chain because it was
created without a proxy`. Other parts of Windows and the sim create small
graphics devices of their own, and ReShade leaves them alone. "Errors compiling
some effects" are about ReShade's own effects (the shader packages chosen in
ReShade's setup), not about AtmosphereMod.

### The EFB app says "No answer"

On the EFB app's Home page, the **Add-on** tile says "Waiting" while the app
waits for the add-on in the sim, which normally answers within a second or two.
If there's still no answer after 20 seconds, the tile turns red and says
"No answer", and its **Troubleshooting** button opens this section. The app
runs, but the add-on isn't answering it, most often because ReShade didn't
load it:

1. **Is ReShade running?** ReShade's banner should appear at the top of the
   screen when the sim starts, and the Home key opens its overlay. If not,
   run ReShade's setup again for `FlightSimulator2024.exe` (DirectX 10/11/12),
   then `Install AtmosphereMod.cmd`.
2. **Is the add-on loaded?** In the overlay's **Add-ons** tab, AtmosphereMod
   should be listed and ticked, and `ReShade.log` should contain
   `Registered add-on "AtmosphereMod"`. If it's unticked, tick it and restart
   the sim. If it's missing, see the table above. With both an MS Store and a
   Steam installation, check that the "sim:" folder the installer showed is
   the one you play.
3. **Does it reach the sim?** The last lines of `weather.log`:

   | Last lines | Meaning |
   |---|---|
   | `connected; waiting for METARs …`, then lines starting with station names | The add-on is fine; see step 4. |
   | `waiting for SimConnect`, and nothing after it | The add-on can't connect to the sim. A possible cause is a `SimConnect.cfg` from a network setup (in Documents or the sim's folder) that sends SimConnect clients elsewhere: rename it to test. |
   | `weather feed stopped by an error: …` | A bug: please report it. |
   | No `weather feed starting` for that session, or no `weather.log` at all | The add-on didn't load: back to step 2. |

4. **`weather.log` looks fine, but the tile still says "No answer":** look at
   the **METAR Link** tile beside it. "Failed" with "CommBus unavailable"
   means the app itself can't reach the sim's CommBus, which carries its
   messages to the add-on. Either way, please report it.

### Reporting a problem

The EFB app's **Report a Bug** button, on its Tools page, opens a new issue
with the mod's versions filled in. Or open one on the
[issues page](https://github.com/tomwhoca/AtmosphereMod/issues). Attach:
- `ReShade.log`, `weather.log` and `install.log` (see above);
- a screenshot of the problem, or of the EFB app's page;
- your graphics card and driver version, Windows version, MS Store or Steam
  version, and ReShade version.

## Known limitations

- METAR anchoring, cloud types and thunderstorms work with live weather only.
  Weather presets and third-party weather engines keep their own cloud layers,
  drawn like cumulus.
- After a sim update, parts of the mod fall back to stock until it is
  re-patched.
- DirectX 12 only. What the mod costs on other PCs: the
  [Performance Guide](docs/performance.md); the EFB app's
  [performance report](#performance-report) measures it on yours.
- On some Radeon cards with 8 GB (the RX 6600 series most of all), the
  picture stutters about once a second with the mod: see
  [The Once-a-Second Hitch on 8 GB Radeon Cards](docs/performance.md#the-once-a-second-hitch-on-8-gb-radeon-cards).
- Aircraft lights in cloud need the sim's Raytraced Shadows. Without them,
  the sim's own light cones show.
- A shared Community Preset can be updated or unshared only from the PC it
  was shared from.
- Inside a dense cloud, the aircraft's outline (a wing's edge against the
  fogged background) can flicker by a pixel or two: MSFS draws its clouds at
  a reduced resolution and rebuilds the full picture over several frames,
  which doesn't match the anti-aliased edge exactly. Cloud density at the
  sim's (0) avoids it.

## Support the mod

AtmosphereMod is free. If you like it and would like to support its
development, you can [buy me a coffee](https://buymeacoffee.com/tomwhoca) or
[donate with PayPal](https://www.paypal.com/donate/?hosted_button_id=CHZN2J8XPLNJU).
The app's **About This Mod** has the same two buttons. Thank you!

## Disclaimer

- AtmosphereMod is unofficial and experimental. It is provided "as is",
  without warranty of any kind, express or implied.
- **You install and use it at your own risk.**
  - It has been developed and tested on a single PC: one CPU, one graphics
    card and driver, one Windows installation.
  - Other hardware, drivers, Windows versions, sim versions and add-ons
    haven't been tested. With them it may not work, or may cause graphical
    errors, crashes or lower performance.
- To the extent permitted by law, the author is not liable for any damage,
  data loss or other harm arising from installing or using it.
- What it changes on your PC:
  - a ReShade add-on next to the sim;
  - an EFB app in your Community folder;
  - an `[ATMOSPHEREMOD]` section in `ReShade.ini`, backed up first;
  - its own folder, `%LOCALAPPDATA%\AtmosphereMod`.

  It changes none of the game's files, and the uninstaller removes what it
  installed.
- If something looks wrong, Ctrl+Shift+F9 switches back to the stock shaders
  at once. To remove the mod completely, run the uninstaller.
- Not affiliated with or endorsed by Microsoft or Asobo Studio. The mod
  contains none of the game's files: it patches only the shaders of your own
  installation, on your own PC.

## Licence

AtmosphereMod is freeware under the [AtmosphereMod Freeware Licence](LICENSE).
In short:
- free to download and use for your personal, non-commercial use, and to show
  in screenshots, videos and streams;
- no re-uploads or redistribution, no modified versions, and no selling,
  without the author's written permission;
- the shaders the installer makes from your copy of the game stay on your PC.

Third-party components keep their own licences (`THIRD-PARTY-NOTICES.txt`).

## Credits

- [ReShade](https://reshade.me) by Patrick Mours (add-on API headers,
  BSD 3-Clause; see `third_party/reshade/LICENSE.md`).
- The atmosphere builds on Eric Bruneton and Fabrice Neyret, "Precomputed
  Atmospheric Scattering" (2008), and Sébastien Hillaire, "A Scalable and
  Production Ready Sky and Atmosphere Rendering Technique" (2020).
- The Microsoft Flight Simulator 2024 SDK: SimConnect and the EFB framework.
- Alex Smart contributed the use of the METARs Active Sky depicts
  ([#41](https://github.com/tomwhoca/AtmosphereMod/pull/41)).
- Bundled with the installer, unchanged and under their own licences: Python
  (Python Software Foundation) and Microsoft's DirectX Shader Compiler (LLVM
  licence).
