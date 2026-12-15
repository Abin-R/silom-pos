# App versions: how we number Brave POS

Agreed 2026-12-09. Follow this for every Play Store and App Store build.

## Two numbers on every build

| | Example | Who sees it | Where it lives | Rule |
|---|---|---|---|---|
| **Version name** | `1.5.2` | People: About screen, store page, backoffice Devices page | `version` in [app.json](app.json) | New for **every store release**, never reused |
| **Build number** | `9` | Google and Apple only | EAS (`appVersionSource: remote`) | Goes up by one on every build. EAS does it (`autoIncrement`), so don't set it by hand |

**Never send two different store builds with the same version name.** The
Devices page (`/backoffice/devices`) only shows the version name. If two builds
share a name, you can't tell which tablets have updated.

## Which part of MAJOR.MINOR.PATCH to bump

| Bump | Example | When |
|---|---|---|
| **PATCH** | 1.5.1 → 1.5.2 | Bug fixes and small changes |
| **MINOR** | 1.5.x → 1.6.0 | New features (e.g. CS background printing) |
| **MAJOR** | 1.x → 2.0.0 | A big redesign, or a change where old tills can't work with the new server |

When MINOR goes up, PATCH goes back to 0. When MAJOR goes up, both go back to
0 (1.9.3 → 2.0.0).

## The version decides which tills get an OTA

`runtimeVersion` uses the `appVersion` policy. So an OTA (`eas update`) only
reaches tablets whose installed version matches the version in `app.json`
when the update was published.

- **OTAs never change the version name.** An OTA is a fix on top of an
  installed version. It shows up as a new update ID on the Devices page.
- **Before you bump the version, save the old one as a branch:**
  `ota/<old version>`, e.g. `ota/1.5.1`. Tablets still on the old version get
  their OTAs from that branch until they have all installed the new store
  build.
- **Until every tablet has the new version,** publish each JS fix twice: from
  `main`, and from the `ota/<old version>` branch.
- **Android and iOS can need separate branches**
  (`ota/1.5.1` for iOS, `ota/1.5.1-android` for Android) if their JS has
  drifted apart.

## Checklist for a store build

1. Pick the next version with the table above, and change `version` in
   [app.json](app.json).
2. Before committing the change, create `ota/<old version>` from main and
   push it.
3. Commit with a message like `chore(app): version 1.6.0 for <what's new>`,
   then push main.
4. Build: `eas build --profile production --platform android` (or `ios`).
   The build number goes up by itself.
5. Once the release is live in the store, tag the commit you built from:
   `git tag v1.6.0 <commit> && git push origin v1.6.0`.
6. Add the release to the changelog below. The same lines can go in the
   store's "What's new".

The `test` profile (`com.bravebrand.pos.test`) is a separate app with its own
build numbers. Its version name follows main, and needs no tag or changelog
entry.

## Changelog

### 1.5.3: Play build 10 (2026-12-15)
- CS kitchen slips: the customer's whole comment prints in bold, including
  the slips the background printer prints with the screen off.
- Includes everything shipped to 1.5.2 by OTA: Re-print on the CS tablet
  prints the kitchen slip, read-only product details, cost hidden on the till,
  dry ice, the CRM member picker, the CS tablet never signing itself out, and
  Sign out moved to Settings.
- Android only. The iPads (iOS 1.5.1) got the bold comment by OTA.

### 1.5.2: Play build 9 (2026-12-09)
- CS kitchen slips print in the background on Android with Epson printers.
  This works with the screen locked, after the app is swiped away, and after a
  restart. On first start, allow notifications and "don't optimise battery".
- Includes everything shipped to 1.5.1 by OTA: CS orders, the read-only CS
  team tablet, and CS edge cases (#23, #24).
- Released as 1.5.2 because this system was agreed after the build had
  started. Under the rules above it would have been 1.6.0.
