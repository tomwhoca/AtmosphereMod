# Performance Guide

How AtmosphereMod works inside the sim, what costs frame time, what the
performance reports you've sent show, and what to try if your frame rate
drops.

## In Short

- In 0.8.0's reports (up to 4 December 2026) the mod adds about 8 % to the
  GPU's time per frame (the median), under a millisecond.
- Most of it is in the clouds. It's highest at cruise height, looking out
  over wide cloud layers.
- With a frame-rate cap, the frame rate hardly moves: the GPU just has less
  time to spare.
- No single setting of the mod's saves much. The sim's render resolution
  matters far more.
- A hitch about once a second on a Radeon card with 8 GB is a known
  problem: see The Once-a-Second Hitch on 8 GB Radeon Cards.

## How the Mod Works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/how-it-works-dark.svg">
  <img alt="The installer patches the sim's shaders on your PC; the add-on swaps them in and hands them your settings every frame." src="performance/how-it-works-light.svg" width="760">
</picture>

The mod has no renderer of its own. When you install it, the installer
takes the sim's shaders from your own copy of the game, about 3,000 of
them, and patches them on your PC. While you fly, the add-on swaps them in
as the sim loads its own, and hands them your settings every frame. That's
why a change in the app shows at once.

So the mod's work runs inside passes the sim runs anyway: the sky, the
haze, the clouds, the clouds' shadows and the weather rebuild. Only Aircraft
lights in cloud adds a pass of its own.

## Where the Time Goes

**The sky and the haze** cost little: a fraction of a millisecond, much the
same wherever you look.

**The clouds** cost the most, and how much depends on the view. The sim
draws clouds by marching along each pixel's line of sight through the cloud
layer, step by step, until the cloud turns opaque or the ray leaves the
layer. To save time, it marches one pixel in 16 each frame and fills in the
rest from earlier frames.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/one-in-sixteen-dark.svg">
  <img alt="Four frames of a 4 x 4 pixel block: each frame marches one more pixel, the others are kept from earlier frames." src="performance/one-in-sixteen-light.svg" width="760">
</picture>

The mod adds its work to every step that finds cloud:

- the light: silver linings, bounced light, the powder effect, the glory,
  your aircraft's shadow;
- the shape: cloud density, cloud types, finer detail;
- the finer steps through clouds near your aircraft.

So the cost follows how many steps find cloud:

- Dense clouds stop the rays early. With Cloud density, a view into thick
  cumulus can cost less than in the sim.
- Thin, wide layers let rays take many steps. Seen from above at cruise
  height, they're where the mod costs most.
- In and near clouds, the finer steps around your aircraft add work.

Your render resolution scales all of it. With DLSS or FSR at a lower render
resolution, there are fewer pixels to march.

## The Once-a-Second Tick

Besides drawing the clouds every frame, the sim rebuilds the weather around
you about once a second: the map of cloud density the clouds are marched
through, and its light. The weather changes slowly, so once a second is
enough; the clouds' fine detail is added every frame on top.

With live weather, the mod does part of its work in that rebuild: it places
the METARs' cloud layers, sorts clouds into types and grows thunderstorms.
Storms' shapes are worked out only where a storm can be. In the reports, a
rebuild takes about 0.9 ms longer with the mod (the median), once a second.
Spread over the frames, that's a few hundredths of a millisecond per frame.

On a few PCs the rebuild takes far longer with the mod: see The
Once-a-Second Hitch on 8 GB Radeon Cards.

## Shader Sets for the Clouds

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/shader-sets-dark.svg">
  <img alt="Four sets: Plain with both features off, Lights, Sides, and Full with both on." src="performance/shader-sets-light.svg" width="760">
</picture>

The sim's cloud renderer comes in 140 variants, for its own settings and
situations. The installer patches each of them four times:

- **Plain:** without the two features below. This runs whenever neither
  is on.
- **Sides:** with Sun-facing cloud sides.
- **Lights:** with Aircraft lights in cloud, on by default while the sim's
  Raytraced Shadows are.
- **Full:** with both.

Why not one shader with switches? A GPU reserves room for a shader's
largest path in every pixel it runs, even where a feature is switched off
and skipped. The bigger the shader, the fewer pixels run at once, and the
whole march slows down. On my PC the clouds take about 3 % less time in the
Plain set than in the Sides set with Sun-facing cloud sides at 0 %. Kept
out of the everyday shader, the two features cost nothing while they're
off.

The add-on runs the set your settings need. The first time you switch one
of these features on in a session, it builds that set in the background
while the previous one keeps running, so the feature can take a moment to
appear.

## Aircraft Lights in Cloud

With the switch on and the sim's Raytraced Shadows on, every frame the mod:

1. copies your aircraft's exterior lights from the sim's list of lights;
2. traces a small shadow map for each of the 32 most important, against the
   sim's ray-tracing scene, so the wings, engines and gear shade the beams;
3. has the clouds note the fog along each line of sight (the Lights set);
4. lights that fog as the clouds are laid over the picture.

It's the only feature with a pass of its own. Off, or without Raytraced
Shadows, none of it runs: the Plain set, no tracing, and the sim's own
light cones. The switch is new, so its cost isn't in the reports yet.

## What Your Reports Show

*As of 5 December 2026: the reports received from 9 November to 4
December 2026, from versions 0.7.1 to 0.8.0. The figures and charts don't
change as new reports come in.*

Between 9 November and 4 December, 495 reports came in from about 287 PCs.
Thank you: they've already shaped the mod. Each report times the mod on
and off, back to back, in the reporter's own view, so it shows what the mod
costs on that PC in that scene.

The comparisons below are between different PCs in different scenes, so
only clear differences count: anything under about 15 % is lost among
them. And two groups of PCs can differ in more than the thing compared:
Sun-facing Cloud Sides below shows how that can mislead. Since 0.8.0 the reports also time each part of the frame; 202 reports
have those times.

### How It Runs

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/runs-dark.svg">
  <img alt="0.7: 51 % no noticeable difference, 39 % noticeable but fine, 11 % too slow to use. 0.8.0: 60 %, 34 %, 6 %." src="performance/runs-light.svg" width="760">
</picture>

In 0.8.0, 60 % of the reporters notice no difference and 6 % find the mod
too slow to use, down from 11 % in 0.7.

### How Much It Costs

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/spread-dark.svg">
  <img alt="Share of reports by the mod's extra GPU time: under 0 % 9 %, 0-5 % 23 %, 5-10 % 32 %, 10-15 % 16 %, 15-20 % 12 %, 20-30 % 6 %, 30 % and more 2 %." src="performance/spread-light.svg" width="760">
</picture>

In 0.8.0 the mod adds 7.7 % to the GPU's time per frame at the median; half
the reports lie between +4 % and +13 %. In time, that's 0.8 ms per frame,
half of them between 0.3 and 1.7 ms. In 9 % of the reports it costs nothing
measurable. The frame rate changed by -0.5 % at the median: see A
Frame-Rate Cap Hides the Cost.

### Where the Extra Time Goes

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/parts-dark.svg">
  <img alt="The mod's extra GPU time per frame: clouds +0.32 ms, haze +0.08, sky +0.04, cloud shadows +0.03, weather rebuild +0.02 per frame, everything else +0.18." src="performance/parts-light.svg" width="760">
</picture>

The clouds take the largest part: +0.32 ms on the sim's own 0.73 ms. Every
other part together adds about 0.4 ms. The rest of the frame's +0.18 ms is
partly small passes the mod also touches, partly the scene changing a
little between the measurements. In one report in ten, the mod's clouds
cost less than the sim's.

### Height Above the Ground

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/height-dark.svg">
  <img alt="The mod's extra GPU time: +6.3 % on the ground or low, +9.6 % from 1,000 to 10,000 ft, +10.3 % above 10,000 ft." src="performance/height-light.svg" width="760">
</picture>

On or near the ground the mod adds 6.3 %; above 10,000 ft, 10.3 %. The
clouds alone go from +0.17 ms on the ground to +0.65 ms above 10,000 ft.
From cruise height you look across whole cloud layers. If you compare
settings, compare them there.

### Graphics Cards

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/cards-dark.svg">
  <img alt="The mod's extra GPU time by card family, 0.7 against 0.8: RTX 50 11.3 % to 7.0 %, RTX 40 7.5 % to 6.2 %, RTX 30 7.2 % to 7.9 %, RX 9000 13.8 % to 10.6 %, RX 7000 20.6 % to 7.6 %, RX 6000 22.8 % to 19.2 %." src="performance/cards-light.svg" width="760">
</picture>

0.8.0 cut the cost on most cards, most of all on the Radeon RX 7000 series
(from +20.6 % to +7.6 %) and the GeForce RTX 50 series (from +11.3 % to
+7.0 %). Radeon cards still pay a little more overall: +9.2 % against
+7.2 %. Not in the clouds, though (+0.33 ms against +0.29 ms); their extra
is in the small passes, the sky and the clouds' shadows. The RX 6000 series
still pays the most, +19.2 % in 11 reports.

### Picture Size and VR

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/setups-dark.svg">
  <img alt="The mod's extra GPU time: up to 1080p +8.8 %, 1440p and ultrawide +8.2 %, 4K and above +5.9 %, VR +10.0 %." src="performance/setups-light.svg" width="760">
</picture>

In proportion, the mod costs least at 4K (+5.9 %). In VR it costs +10 %,
and 20 % of the VR reports find it too slow to use, against 9 % of all
reports.

### Sun-Facing Cloud Sides

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/sides-dark.svg">
  <img alt="Reports with Sun-facing cloud sides on: 7 % in the week of 9 November, 46 %, 53 % and 55 % in the weeks after. Measured on my PC in one view: the clouds take 6 % longer with it on." src="performance/sides-light.svg" width="760">
</picture>

Since mid-November about half the reports have Sun-facing cloud sides on,
after a popular community preset turned it on.

Its cost is small, and measured in one view on my PC, with frames
alternating between on and off: the clouds take about 6 % longer with it
on. In a typical report that's well under 0.1 ms.

The reports can't show it, and they show why comparing groups of PCs needs
care. In 0.8.0 the clouds' extra time is even a little lower with it on
(+0.28 ms) than off (+0.33 ms). But the two groups differ in more than this
setting:
- 83 % of the reports with it on also have Solid clouds (the setting before
  Cloud density) at 1.5 or more, against 21 % with it off. Denser clouds stop
  the march sooner.
- Their scenes' clouds cost the sim less to begin with: 0.67 ms against
  0.77 ms.

Measured against the sim's own clouds, the mod's cost a little more with
it on (x1.53 against x1.46), as they should, but by too little to tell
apart from the differences between PCs.

### The Sim's Cloud Quality

In the reports, the sim's own clouds cost less at High than at Ultra
(0.56 ms against 0.74 ms, medians), but the mod's extra is about the same
(+0.31 ms and +0.33 ms). These are different PCs again, so take it as a
hint, not a measurement. Too few reports use Medium or Low to tell.

### A Frame-Rate Cap Hides the Cost

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/frame-rate-dark.svg">
  <img alt="With a frame-rate cap: 9.1 % more GPU time, 0.3 % fewer frames. No cap, frame generation: 7.7 % and 3.2 %. No cap, no frame generation: 10.2 % and 0.9 %." src="performance/frame-rate-light.svg" width="760">
</picture>

With a frame-rate cap (V-Sync or a frame limit), the frame rate barely
moved (-0.3 %) while the GPU took 9 % longer per frame: it had time to
spare and used some of it. Without a cap but with frame generation, the
frame rate fell by 3.2 %. Without either, most reporters were limited by
the CPU and lost 0.9 %.

So the frame rate is a poor measure of the mod's cost, and the report's GPU
time a good one. A cap that holds with the mod off may not hold with it on
if your GPU had little time to spare.

### The Once-a-Second Hitch on 8 GB Radeon Cards

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="performance/hitch-dark.svg">
  <img alt="99 % of frames take less than: 8 GB Radeon cards 143 ms with the mod, 26 ms without; 8 GB GeForce cards 34 and 34 ms; all other cards 29 and 26 ms." src="performance/hitch-light.svg" width="760">
</picture>

17 reports from 6 PCs show their slowest frames at more than 90 ms with
the mod against less than 50 ms without, and most say the stutters are
frequent. 11 of them come from Radeon cards with 8 GB, mostly the RX 6600
and 6600 XT: 11 of the 13 reports from such cards, from 4 PCs. None of the
50 reports from 8 GB GeForce cards shows it.

The 0.8.0 reports put it in the weather rebuild: about 1.6 ms per frame on
average against 0.01 ms without the mod, so each rebuild takes 50 to
120 ms. The same PCs show it with Clouds follow the METARs at 0 % or 100 %,
with Thunderstorms on or off and with Sun-facing cloud sides on or off,
and none of them had other ReShade add-ons. I'm looking into it. Until
then, switching the mod off with the app's Mod switch is the only cure, and
reports from these cards help me most.

### What the Reports Can't Tell

- What each setting costs: settings change together with PCs and scenes.
  I measure those on my own PC.
- Flying inside cloud: few reports were made there.
- Aircraft lights in cloud: the switch is new.

## Settings and Their Cost

No single setting of the mod's saves much. The reports can't tell PCs with
a setting on from those with it off, and on my PC the biggest switches are
worth a few per cent of the clouds' time each. Here's how each works.

**Off means no work at all:**

- **Sun-facing cloud sides:** the Sides set, and its light on every step
  that finds cloud. About 6 % of the clouds' time on my PC while it's on.
- **Aircraft lights in cloud** (on by default, and only with the sim's
  Raytraced Shadows): see above.
- **Thunderstorms** (off by default): the storms in the weather rebuild,
  and their anvils in the clouds. About 3.5 % of the clouds' time on my PC
  while they're on.
- **Distant clouds fade creamy, not grey:** the haze's colour on distant
  clouds, worked out only where it shows.
- **Cloud types:** at 0 %, every cloud is drawn as cumulus and the types'
  work is skipped.

**Only where it matters:**

- **Your aircraft's shadow on clouds:** worked out only where the shadow
  can fall.
- **Cloud density's** finer steps and **Structure inside clouds:** only
  near your aircraft.

**Depends on the view:**

- **Cloud density:** denser clouds stop the march sooner, so higher values
  can make clouds cheaper.
- **Soft cloud edges:** higher values soften the rims and cost a little
  more.
- **Fix pixelated clouds issue:** far-away pixels get the same check as
  near ones: a few more reads where clouds are distant.

The rest are values in work the mod does anyway, so changing them doesn't
change the cost. That's true of most of the Sky & Haze page.

## If Your Frame Rate Drops

1. **Check it's the mod.** Switch it off with the app's Mod switch (or its
   key, Ctrl+Shift+F9 unless you've changed it) and compare in the same
   view. Mod Clouds off shows the sim's clouds, but the mod's cloud shader
   still runs with its features skipped; only the Mod switch gives you the
   sim's own shaders.
2. **Measure.** The Performance Report on the Tools page times the mod on
   and off in your own view, and sends me the result if you want. Measure
   at cruise height above the clouds if you can, where the mod costs most.
   With a frame-rate cap or frame generation, look at the GPU time, not the
   frame rate.
3. **A hitch about once a second,** above all on an 8 GB Radeon card: see
   The Once-a-Second Hitch on 8 GB Radeon Cards, and please send a report.
4. **The sim's own settings** scale the clouds, and the mod with them:
   render resolution (DLSS or FSR) above all. Lower cloud quality makes the
   sim's clouds cheaper, but not the mod's extra.
5. **Then the mod's switches:** Sun-facing cloud sides at 0 %, Aircraft
   lights in cloud off, and Thunderstorms off if you've turned them on.
   Each is worth a few per cent of the clouds' time at most.

<!-- repo only -->
*The figures and charts come from the reports received up to 4 December
2026, drawn by [tools/perf_charts.py](../tools/perf_charts.py) from a
download of the report sheet.*
<!-- /repo only -->
