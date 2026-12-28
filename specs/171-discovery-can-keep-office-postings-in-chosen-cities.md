---
spec: 171
title: Discovery can keep office postings in chosen cities
status: accepted
approved: yes
milestone: M9
depends: [031, 032, 053, 055, 139, 169]
---

# Spec 171: Discovery can keep office postings in chosen cities

## Problem

Discovery rejects every hybrid and on-site posting on the industry and
focused kinds. That is right for a city the candidate cannot commute to. It
is wrong for the city they live in: an office job there is one they can take,
and today it never reaches the tracker.

Three checks reject such a posting. The location gate reads "hybrid" or
"on-site" in the location field. The same gate asks a LinkedIn posting for
remote evidence in its text. The LinkedIn page check rejects a posting whose
own page does not declare it remote (spec 055).

## Scope

- `services/api/src/harrier/screening/rules.py`: the exception in the
  location gate.
- `services/api/src/harrier/screening/pipeline.py`: the page check honours it.
- `services/api/src/harrier/screening/focused.py` and
  `services/api/src/harrier/tracker/store.py`: the other callers of the gate.
- `services/api/src/harrier/screening/policy.py`: the setting is part of the
  policy version.
- `services/api/src/harrier/discovery.py`: reads the setting and passes it.
- `services/api/src/harrier/userconfig/`: validates the setting.
- `services/api/src/harrier_cli/main.py`: `reconsider` reads the setting.
- `apps/web/src/features/config/DiscoveryEditor.tsx`: a field for the cities.
- `config/discovery.example.json`: the setting, empty.
- `.ai/rules/product-invariants.md`: the invariant names the exception,
  compiled with `aie sync`.
- Tests beside each, with synthetic postings.

## Behavior

### The setting

The stored `discovery` configuration gains `office_cities`, a list of city
names. Absent or empty means no city, and leaves discovery exactly as it is
today. A value that is not a list of non-blank strings is refused when it is
stored, and a stored one fails the run with a message naming the key, before
anything is fetched. The message never repeats the value.

Which city a candidate lives in is personal data. It is stored only in the
owner's configuration. The example file, tests and documents use a synthetic
choice.

Settings shows it as "Cities where hybrid and on-site jobs are kept", one
city per line. Saving keeps every other setting of the `discovery` value.

### The exception

A posting is an office match when one of its locations names a chosen city as
a whole word. Case and Turkish letters are ignored, so "İzmir" and "Izmir"
match alike. Only the location field is read, never the title or the
description.

An office match:

- is not rejected for saying hybrid or on-site,
- needs no remote evidence in its text,
- is not rejected by the LinkedIn page check, and its page is not fetched
  for that check.

Every other gate still applies to it: hold, title, duplicate and, when the
owner turned it on, `turkiye_confirmed_only` (spec 169). A posting that is not
an office match is judged as it is today.

The exception applies to the industry and focused kinds. Academic runs
ignore the setting: their region is the search entry's `countries` (spec 097).

### Changing the cities

The cities are part of the policy version a run records, so a posting
rejected before a city was added can be reopened with
`harrier reconsider --apply`. The order, case and repetition of the list do
not change the version. With no city, the recorded version is the one
recorded before this spec. Rows already in the tracker are not changed.

### Change to an earlier rule

The product invariant says hybrid and on-site are rejected on location
signals. With a city chosen, an office match is the one exception. The
invariant holds unchanged while the list is empty.

## Failure modes

- **The location names only a district.** The posting is not an office match
  and is judged as today. The owner can add the district as another entry.
- **The city is not one spec 122 knows.** With `turkiye_confirmed_only` on, a
  location naming only that city is `unknown` and is still rejected.
- **The searches ask for remote work.** The exception judges what is fetched.
  A LinkedIn search carrying the remote filter returns few office jobs, so the
  owner adds a search for the city without it.

## Acceptance criteria

- [ ] With the setting absent or empty, a fixed set of postings gives the same
      rows, counts and policy version as before
      (planned test_no_office_city_changes_nothing).
- [ ] A hybrid and an on-site posting in a chosen city are added, and the same
      postings in another city are rejected
      (planned test_office_postings_are_kept_only_in_a_chosen_city).
- [ ] A LinkedIn posting in a chosen city with no remote evidence is added and
      its page is not fetched for the workplace check
      (planned test_an_office_match_skips_the_linkedin_page_check).
- [ ] The city in the title or description alone is not a match, nor is part
      of a longer word (planned test_only_the_location_names_the_city).
- [ ] Turkish letters and case are ignored
      (planned test_a_city_matches_in_either_spelling).
- [ ] Hold, title, duplicate and `turkiye_confirmed_only` still reject an
      office match (planned test_the_other_gates_still_apply).
- [ ] A shared run applies it to the focused track
      (planned test_a_focused_placement_keeps_an_office_match).
- [ ] An academic run ignores it
      (planned test_an_academic_run_ignores_the_office_cities).
- [ ] `reconsider` reopens a posting rejected before its city was added
      (planned test_reconsider_reopens_an_office_match).
- [ ] A value that is not a list of non-blank strings is refused on write and
      fails a run without printing it
      (planned test_a_bad_office_cities_value_is_refused).
- [ ] The Settings field saves the cities and keeps the other keys (planned web
      test in the discovery editor's test file).

## Proof / origin

The location gate is `remote_region_allowed` in
`services/api/src/harrier/screening/rules.py`. The page check is
`page_workplace_verdict` in `services/api/src/harrier/screening/linkedin.py`,
called by `screen_jobs` in `services/api/src/harrier/screening/pipeline.py`.

## Limitations

- An office match does not say how many office days the job asks for.

## Out of scope

- Distance or commute time.
- Hybrid postings in any other city.
- Any change to the score.
- The LinkedIn search addresses, which are configuration.
