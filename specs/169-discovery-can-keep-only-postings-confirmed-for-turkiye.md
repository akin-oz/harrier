---
spec: 169
title: Discovery can keep only postings confirmed for Türkiye
status: accepted
approved: yes
milestone: M9
depends: [031, 055, 120, 122, 139]
---

# Spec 169: Discovery can keep only postings confirmed for Türkiye

## Problem

Spec 122 records whether each posting can engage a person based in Türkiye.
It never acts on the answer: "The assessor never rejects a posting"
(`specs/122-each-posting-says-whether-it-can-hire-from-turkiye.md`). Every
posting that passes the other gates becomes a prospect, whatever its verdict.

A candidate who can only take work from an employer hiring in Türkiye has to
open each prospect to find the few that qualify. Pointing the LinkedIn
searches at Türkiye narrows what is fetched. It does not cover the job
boards, and it guarantees nothing about what is added.

## Scope

- `services/api/src/harrier/screening/pipeline.py`: one new gate.
- `services/api/src/harrier/discovery.py`: reads the setting and passes it.
- `services/api/src/harrier/screening/policy.py`: the setting is part of the
  policy version.
- `services/api/src/harrier/userconfig/`: validates the setting.
- `services/api/src/harrier_cli/main.py`: `reconsider` compares with the
  version a run records.
- `apps/web/src/features/config/DiscoveryEditor.tsx`: a checkbox, styled in
  `config.css` beside it.
- `config/discovery.example.json`: the setting, off.
- Tests beside each, with synthetic postings.

## Behavior

### The setting

The stored `discovery` configuration gains `turkiye_confirmed_only`, a
boolean. Absent means `false`, and `false` leaves discovery exactly as it is
today. A value that is not a boolean is refused when it is stored, and a
stored one fails the run with a message naming the key, before anything is
fetched. It is never read as `false`, because that would silently let every
posting in.

Settings shows it as "Only add postings confirmed for Türkiye". Saving keeps
every other setting of the `discovery` value. A key beginning with `_` is a
note and is dropped, as before.

Settings never turns a bad value into "off". It does not save while the value
is neither true nor false, until the owner ticks or clears the box. It does
not save over stored settings it could not read: those are reset to the file
first, so no other setting is lost unseen. If a readable value arrives after
the page read a bad one, the page asks to be reloaded before it saves.

`harrier config import` checks the setting before it stores anything, so a
bad value refuses the whole import.

### The gate

When the setting is on, a discovery run on the industry track adds a posting
only if spec 122's rule assessment gives it the verdict `confirmed`. A
shared run (spec 139) applies the same gate to the focused track.

- `possible`, `unknown` and `excluded` are all rejected, with the one reason
  `turkiye_not_confirmed`, counted in the run's `rejected_counts`.
- The gate runs after every existing gate and after the description is
  fetched, on the text the score reads. No existing gate changes.
- The rejection is recorded in the seen state like any other (spec 031).
- The verdict is the rule's. This spec changes no phrase table.

### Turning it on and off

The setting is part of the policy version a run records, so postings
rejected by this gate can be reopened with `harrier reconsider --apply` once
it is turned off. Rows already in the tracker are not changed by turning it on.

While the setting is off, the recorded version is the one recorded before
this spec, so no stored decision becomes stale. While it is on, the version
also covers spec 122's tables, because they now decide. The version stored
with a score does not change either way.

### What it does not touch

Manual capture and `harrier add` are not gated: the candidate chose that
posting. Academic runs are not gated: their region is the search entry's
`countries` (spec 097).

### Changes to earlier rules

- Spec 122 says an assessment never rejects a posting. With this setting on,
  a discovery run does. The assessor itself stays pure.
- The product invariant says EU-permit and EU-entity phrases are "positive
  scoring signals, never filters". With this setting on, a posting whose only
  evidence is such a phrase is `possible`, so it is not added. The invariant
  holds unchanged while the setting is off. Its wording in `.ai/` gains this
  exception in the implementing change, compiled with `aie sync`.

## Failure modes

- **A real Türkiye posting is missed.** `confirmed` needs the location field
  to name Türkiye or one of five cities. A location naming only another city
  is `unknown` and is rejected. The run summary shows the count.
- **Few or no prospects.** Most assessed postings are not `confirmed`. A run
  that adds nothing because of this gate is a success, and its summary names
  the reason.
- **The local file is not valid JSON.** An unreadable `config/discovery.json`
  already reads as no settings, so the gate is off. This applies only to a
  local install with nothing stored. The stored value is always checked.

## Acceptance criteria

- [x] With the setting absent or `false`, a run over a fixed set of postings
      gives the same rows and counts as before (`test_the_gate_is_off_by_default`).
- [x] With it on, only the `confirmed` posting of four, one per verdict, is
      added, and the other three count under `turkiye_not_confirmed`
      (`test_only_confirmed_postings_are_added`).
- [x] An EU-permit posting is rejected with it on and added with it off
      (`test_an_eu_permit_posting_is_gated_only_when_on`).
- [x] A shared run gates the focused track too (`test_the_gate_covers_a_focused_placement`).
- [x] Changing the setting changes the policy version (`test_the_setting_moves_the_policy_version`).
- [x] A value that is not a boolean is refused on write and fails a run
      (`test_a_non_boolean_setting_is_refused`).
- [x] `harrier add` and an academic run ignore it
      (`test_manual_adds_are_not_gated`,
      `test_an_academic_run_ignores_the_confirmed_only_setting`).
- [x] The checkbox saves the setting and keeps the other keys
      (`apps/web/src/features/config/DiscoveryEditor.test.tsx`,
      "the confirmed-only checkbox saves the setting and keeps the other keys").
- [x] Settings does not save a value that is not a boolean as off, and does
      not replace settings it could not read
      (`apps/web/src/features/config/DiscoveryEditor.test.tsx`,
      "a confirmed-only value that is not a boolean is not saved as off",
      "settings that could not be read are not replaced by a save" and
      "a draft built from unreadable settings is not saved over a later readable value").
- [x] A bad value in the file refuses the whole import
      (`test_a_bad_confirmed_only_value_refuses_the_whole_import`).
- [x] `reconsider` agrees with a gated shared run
      (`test_reconsider_agrees_with_a_gated_shared_run`).

## Proof / origin

The verdicts and their tables are spec 122's, in
`services/api/src/harrier/screening/eligibility.py`. The gate order is
`screen_jobs` in `services/api/src/harrier/screening/pipeline.py`.

## Limitations

- `confirmed` says the posting's location names Türkiye. It does not say the
  employer is a Turkish company, or that it hires on payroll. Spec 122 keeps
  geography and hiring route apart, and few postings name the route.

## Out of scope

- Detecting whether the employer is registered in Türkiye.
- Requiring the `employee` route.
- More Turkish cities in the phrase table (spec 122 owns it).
- Rejecting prospects already in the tracker.
- The LinkedIn search addresses, which are configuration.
