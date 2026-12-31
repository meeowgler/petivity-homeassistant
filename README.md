# Purina Petivity for Home Assistant

A custom integration for the [Purina Petivity Smart Litter Box Monitor](https://www.petivity.com/products/smart-litter-box-monitor). It reads your household's monitors, cats and litter box visits from the Petivity cloud.

> **Unofficial.** This is not affiliated with or endorsed by Purina or Nestlé. It uses the same private API as Petivity's own web app, which can change without notice.

Discussion and questions: [Home Assistant Community thread](https://community.home-assistant.io/t/purina-petivity-smart-litter-box-monitor-integration-hacs/1026566). Bugs: [GitHub issues](https://github.com/meeowgler/petivity-homeassistant/issues).

## Why cloud only

The monitor has no local interface. It sleeps with Wi-Fi off, wakes after a visit, uploads a few kilobytes to Petivity, and disconnects again, typically within about five minutes. There is nothing on your network to talk to, so this integration polls the cloud every five minutes. Expect new visits to appear a few minutes after the cat leaves the box.

## What you get

**One device per monitor**

| Entity | Notes |
|---|---|
| Battery | `null` (unknown) when the monitor runs on mains power |
| Battery warning | Petivity's own low-battery flag |
| Last upload | When the monitor last reached Petivity; a good "is it alive" check |
| Visits today, Urinations today, Defecations today | All cats, since local midnight |
| Last visit | Most recent cat visit, kept across midnight |
| Last scooped | When Petivity last classified an event on this monitor as the litter being scooped. Unknown until the first scoop, then kept across restarts |
| Power mode, Wi-Fi signal, Upload warning, Firmware update available | Diagnostic |
| Sensor firmware, Wi-Fi firmware | Diagnostic, disabled by default |
| Visit (event) | Fires once per new cat visit, with `cat`, `visit_type`, `weight_kg`, `duration_s` and `started`. Visits already there when Home Assistant starts do not fire again |
| Scoop (event) | Fires once per new scoop, with `started`. One cleaning can count as several scoops a minute or two apart. Scoops already there when Home Assistant starts do not fire again |

**One device per cat**, named "Petivity <cat>" so its entities do not collide with the same cat in other pet integrations

| Entity | Notes |
|---|---|
| Weight | From the latest weighed visit; outliers are ignored. Pounds on a US-customary system, kilograms otherwise |
| Last visit, Last visit type, Last visit duration | Type is urination, defecation, both, or no elimination |
| Visits today, Urinations today, Defecations today | Since local midnight |

With a Smart Feeder, each cat also gets:

| Entity | Notes |
|---|---|
| Last meal, Last meal amount | The amount is unknown when cats ate together, because Petivity then only reports a total |
| Eaten today | Since local midnight |

**One device per Smart Feeder** (new in the 0.5.0 test versions)

| Entity | Notes |
|---|---|
| Kibble | How full the feeder is, as Petivity reports it (for example `LOW`) |
| Next dispense | From the feeder's schedule. Its times carry no time zone, so Home Assistant's is used |
| Last dispense, Last dispense weight | The last scheduled dispense that worked, kept across midnight and restarts. Feeding by hand doesn't show up here. The weight is Petivity's own number, not grams: a 12 g portion read 4.8 |
| Unidentified food today | What was eaten since local midnight in meals not credited to any cat. Label them in the app and it moves to that cat. One for the household, on the first feeder |
| Jammed, Tipped over, Battery warning | |
| Battery | Unknown on wall power without batteries |
| Connectivity, Power mode, Wi-Fi signal | Diagnostic |

If you add your first feeder later, reload the integration so it looks for one.

**Cat attribution depends on your labels.** Petivity only credits a visit to a cat once it has been identified, either automatically or by you labeling it in the app. Unlabeled visits still count on the monitor, but not on any cat.

## Installation

### HACS

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/meeowgler/petivity-homeassistant`, category **Integration**.
2. Install **Purina Petivity**, then restart Home Assistant.

### Manual

Copy `custom_components/petivity` into your Home Assistant `config/custom_components/` folder and restart.

## Setup

In Home Assistant: **Settings → Devices & services → Add integration → Purina Petivity**, choose **Email and password**, and enter the ones for your Petivity (Purina) account — the same ones you use in the Petivity app.

The integration signs in the way the app does (Purina's hosted login), stores the resulting session, and renews it on its own. If sign-in ever stops working — for example after a password change — Home Assistant raises a **re-authentication** prompt for the new password.

> If your account uses **Sign in with Apple** or **Sign in with Google** and has no password, choose that option instead and follow [Sign in with cookies](#sign-in-with-cookies).

> If Purina asks to confirm your identity with a code sent to your phone (its "Verify Your Identity" step), Home Assistant asks for that code after the password. Some accounts get a text message right away; others first choose between a voice call and a text message. The session is then renewed on its own, so the code is only needed again if Home Assistant ever asks you to sign in again.

### Sign in with cookies

For accounts that only use Apple or Google. You sign in with a browser and give the integration the session it gets:

1. In a desktop browser, go to **https://api.petivity.com/** and sign in. The page may show little or nothing afterwards. That's expected; only the cookies matter.
2. Open the developer tools (F12), then **Application** (Chrome, Edge) or **Storage** (Firefox) → **Cookies** → `https://api.petivity.com`.
3. Copy the values of **`id_token`** and **`refresh_token`**.
4. In Home Assistant, choose **Apple or Google, without a password** and paste both.

The integration keeps this session renewed, but Petivity ends it after about a month. Home Assistant then asks you to sign in again: repeat the steps and paste the new values. With an email and password this isn't needed, so use those if you can.

## Smart Feeder

The feeder entities are new and were built without a feeder at hand. If something looks wrong, the diagnostics download (**Settings → Devices & services → Purina Petivity → ⋮ → Download diagnostics**) includes what Petivity reports about it: status, schedule, dispenses and meals. Names, serial numbers and Petivity IDs are removed. Post that file in an issue.

## Privacy

Your email, password (or the two cookies) and the renewed session tokens are stored in Home Assistant's config entry, like any other integration credential, and the integration talks only to `auth.purina.com` (sign-in) and `api.petivity.com` (data). All of them are redacted from diagnostics downloads, which also replace every Petivity ID with an alias and redact names and serial numbers, so a diagnostics file attached to a public issue does not identify the account.

## Development

`pytest` runs the unit tests (`pip install -r requirements_test.txt` first); CI runs them with hassfest and the HACS check on every push.

`tests/live_check.py` separately runs the API client, the event aggregation and every sensor's value function against your real account, outside Home Assistant:

```bash
PETIVITY_ID_TOKEN=... PETIVITY_REFRESH_TOKEN=... python tests/live_check.py
```

It needs a Python environment with Home Assistant installed.

## License

MIT
