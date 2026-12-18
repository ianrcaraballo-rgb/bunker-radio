# Privacy Policy

**Effective date: December 18, 2026**

This policy covers the Bunker Radio companion apps for iOS and Android ("the apps") and the Bunker Radio
receiver software ("the receiver") that runs on your own computer.

## The apps collect no personal data

- No accounts, no sign-in.
- No analytics, no advertising, no tracking.
- Nothing is sent to the developer or to any third party.

## What the apps connect to

The apps talk only to your own receiver: on your local network, or through a private network of your own
(for example a VPN such as Tailscale). They use local network access to find the receiver (Bonjour) and to
control it.

The receiver's address and the apps' settings are stored only on your phone. Radio audio is streamed from
your receiver to your phone; it is not recorded or uploaded anywhere.

The Android app checks this project's GitHub releases for app updates. That request goes to GitHub and is
covered by [GitHub's privacy policy](https://docs.github.com/site-policy/privacy-policies/github-general-privacy-statement).

## What the receiver connects to

The receiver runs on your computer and keeps its settings there. To show public information it fetches
data from public services, which see the request (and your internet address) like any website would:

- **Approximate location** from your internet connection (ipinfo.io or ipapi.co), until you set the location
  yourself; place-name search (Open-Meteo).
- **Weather** for the receiver's location (Open-Meteo, or the source you choose).
- **Aircraft near you** for the radar (adsb.fi or adsb.lol), which receive the receiver's location to
  answer; the radar's map data (OpenStreetMap's Overpass service, OurAirports).
- **Updates** of the receiver software (GitHub).
- Only if you set them up: the services you choose for the status board (for example a solar or battery
  system, a weather station, a calendar, Meshtastic), using the details you enter, which stay on your computer.

No personal data is sent to the developer.

## Children

The apps and the receiver are not directed at children, and collect no data from anyone.

## Changes and questions

Changes to this policy are published on this page with a new effective date. Questions: open an issue at
<https://github.com/ianrcaraballo-rgb/bunker-radio/issues>.
