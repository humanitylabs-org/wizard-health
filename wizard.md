---
wizard: 0.2
id: wizard-health
name: Health
type: view
category: app
version: 0.31.1
summary: Your recovery, sleep and activity from your wearables, each in one plain sentence, every day as a square like a GitHub graph.
tags: [data]
license: MIT
icon: icon.png
source: https://github.com/oscarhenrycollins/wizard-health
runtime:
  package: source
  kind: runtipi
  config: runtipi/config.json
  compose: runtipi/docker-compose.yml
api:
  port: 8826
  path: /api
  spec: openapi.json
mcp:
  path: /mcp
  port: 8826
  transport: streamable-http
skill: skill/SKILL.md
view:
  path: /
  port: 8826
  source:
    path: web
    build: python3 app/build_view.py
    dist: web
provides: [health]
system: false
uses: [health-data, notifications]
needs: []
health: /healthz
switches:
  contract: wizard.app-switches/1
  path: /api/switches
---

# Health

A health tracker over the wearables you connect, in plain words, with one traffic light for everything: **green good, yellow okay, red needs attention** (grey = no data). Glance at it and read "green, green, green" or "green, yellow, yellow".

- **Recovery · how ready your body is**: Ready (67–100) green, So-so (34–66) yellow, Run down (0–33) red.
- **Sleep · did you get enough**: judged against what your body needed. 85% of your need or more is green (Enough), 70–85% yellow (A bit short), under 70% red (Short).
- **Activity · did it match your recovery**: effort is not good or bad by itself, so Health compares it with that day's recovery (WHOOP's guidance: Ready about 14–18 on the 0–21 scale, So-so about 10–14, Run down under 10). Inside the target, or resting on a run-down day, is green (Right amount); a little outside is yellow (A bit much / Room to push); well over is red (Too much for today). Doing less is never red.

Each gets one card for the selected day, filled with that day's colour: a big number, a word, one plain sentence and the few numbers behind it (heart rate variability, resting heart rate, blood oxygen and skin temperature; sleep stages; the day's target, calories, steps and workouts). Below it, **every day as a square**, like a GitHub contribution graph, with one shared legend. Tap a square to see that day everywhere (Back to today and Back return to today).

In a wide window all three sit in one row, Activity (the one to act on) half the width and Recovery and Sleep a quarter each; all three move together. In a narrow window (a phone) you see one at a time and pick Activity or Recovery & sleep in a bar at the bottom (it opens on Activity, which says how much more to do today), within reach of your thumb; the squares are big enough to tap, about the last three months fit the screen and older weeks scroll sideways.

A dot in the corner shows how fresh your sources are and opens them.

**Blood results**: drop in a lab report (a PDF is read in Health; a photo or a scan is read by your Wizard when you tap *Ask Wizard to read it*), paste report text or type one value. Every read row waits for you to check it and tap Save. Health keeps one unit per marker (g/dL or g/L, mg/dL or mmol/L, /mm³ or 10³/µL all line up), shows your **biological age** (Levine PhenoAge from nine markers) next to your real age, each marker with a one-line meaning, its latest value, a small trend and the same green / yellow / red, and a **What to ask the lab for** list (CBC with differential, CMP, hs-CRP, fasting about 8 hours; HbA1c, lipids or ApoB, vitamin D and TSH if you can). Agents: `health_blood_results`, `health_biological_age`, `health_blood_lab_list`, `health_blood_report`, `health_blood_add`.

**Snapshot**: the top of Health says in a line or two how your body is doing overall, how many nights in a row it has been off, whether that is better or worse than the nights before, and what to do today. Under it, activity against recovery, then resting heart rate, HRV, wrist temperature change and breathing rate, each with how far it is from your own usual, whether that is **a bit off** or **off**, its direction over the last week and the date it was measured. A night without a reading says "No reading" and the first week says "Still learning"; neither is ever shown as normal. Your usual comes from your normal nights only: the latest nights and nights on which something was off do not count, so being ill does not stretch it. Resting heart rate 5 bpm or more above usual, or a temperature change of +0.5 °C or more, never shows as usual.

**How much a reading matters**: each Snapshot reading gets a thin bar with your normal range, a wider a-bit-off range and a dot for the night, all on one scale, and says "4× your normal swing" instead of "+13": how far it is from your usual, divided by how much it normally moves from night to night. With too few nights to know that, it says so and draws no bar.

**Usual from all your history**: your usual and normal swing come from every normal night Health has from the same strap. WHOOP and NOOP read the same strap, so their nights are one history with one value per night. When two apps read resting heart rate, HRV or breathing rate at clearly different levels, or one app's own readings jumped to a new level, the older nights are first moved onto the scale your main app reads on now; an app with fewer than 7 nights waits until its level is known. Snapshot says how many nights it used and which ones were adjusted.

**Four tabs**: Health opens on **Snapshot**, with **Activity & Fitness**, **Recovery & Sleep** and **Blood** each in its own tab, across the top of a wide window and at the bottom of a phone. Snapshot, Fitness and Blood each start with one card like Activity's: a number and one sentence that says what to do, with every value as a short row under it. Snapshot's rows say how far each reading is from your usual; tap a row for its two-week line and range. Every card shows its figures without a tap, also on a phone. Under the Activity card, with the day's target, Fitness shows your VO2max (estimated or measured) and your resting heart rate and HRV averages, with their own date. Blood lists every result with its range, date and status, what is out of range first; tap one for its history, and *Add results* holds every way to add one.

**Say when last night is not in yet**: from 4:00 in the morning until last night's readings arrive, Snapshot and Recovery & Sleep say Health is waiting for them and when your wearable last synced. The older numbers are grey and carry their day, and it clears by itself.

**Fitness**: standard measures a doctor would recognise, worked out from your wearable's raw data rather than a brand's own score: this week's **active minutes** against the WHO goal of 150 (when your wearable counts them, e.g. NOOP), your **VO2max** (30-day median) with a **VO2max age** from the FRIEND registry norms for your age and sex (an estimate, not a lab test), and resting heart rate and HRV (RMSSD) as 7-day averages with a 30-day line. With blood results too, Blood adds a combined biological age: the mean of PhenoAge and VO2max age. Agents: `health_fitness`.

Health reads every connector app that fills the `health-data` spot (contract `wizard.health-data/1`, see `docs/health-data-contract.md`): WHOOP, Oura, Fitbit, Polar, Withings or any other, with no change to Health. Sources lists each one (connected, behind, or not set up with a **Set up** link to its own app). With two or more connected you pick the **main** source; each day uses its numbers, and anything it missed that day comes from another wearable with a small "from Oura" note. Activity targets follow each wearable's own scale. A wearable that gives no recovery score shows "No score from …", never a made-up one. Connecting happens in each connector's own app; Health never asks for a wearable's keys. It keeps its own copy of the days it has read, so the screen and your agent stay fast, and other apps (such as a morning report) can read the daily summary at `GET /api/summary`. The Morning Report reads its Health section from `GET /api/report` (shared report-section format), which says when you woke (`woke_at`, straight from your wearable) and whether last night is final yet (about 30 minutes after you wake), so the report can turn final as soon as you are up. Agents ask the same with `health_wake`.
