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
- `services/api/src/harrier/screening/focused.py`,
  `services/api/src/harrier/tracker/store.py` and
  `services/api/src/harrier/capture.py`: the other callers of the gate.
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
today. A value that is not a list of names, each holding a letter, is refused when it is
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
- needs no remote evidence and no preferred region in its text,
- is not rejected by the LinkedIn page check, and its page is not fetched
  for that check.

Every other gate still applies to it: hold, title, region, duplicate and, when
the owner turned it on, `turkiye_confirmed_only` (spec 169). A posting that is not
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

### Amendment, 2026-12-28, while implementing

- `services/api/src/harrier/capture.py` joins the scope. A manual add on a
  focused track names the gate it fails, and it calls the same gate.
- The region rule is named among the gates that still apply. A location naming
  a chosen city in a country outside EMEA is rejected, as it is today.
- An office match needs no preferred region in its text either. The chosen
  city is that evidence.
- A city name needs at least one letter, so an entry such as "-" is refused.
- `harrier move` and a manual add on a focused track read the setting too. A bad
  value makes them refuse, naming the key, and nothing is written. A move
  refuses whether or not the posting has a cached description.

## Failure modes

- **The location names only a district.** The posting is not an office match
  and is judged as today. The owner can add the district as another entry.
- **The city is not one spec 122 knows.** With `turkiye_confirmed_only` on, a
  location naming only that city is `unknown` and is still rejected.
- **The searches ask for remote work.** The exception judges what is fetched.
  A LinkedIn search carrying the remote filter returns few office jobs, so the
  owner adds a search for the city without it.

## Acceptance criteria

- [x] With the setting absent or empty, a fixed set of postings gives the same
      rows, counts and policy version as before
      (`test_no_office_city_changes_nothing`).
- [x] A hybrid and an on-site posting in a chosen city are added, and the same
      postings in another city are rejected
      (`test_office_postings_are_kept_only_in_a_chosen_city`).
- [x] A LinkedIn posting in a chosen city with no remote evidence is added and
      its page is not fetched for the workplace check
      (`test_an_office_match_skips_the_linkedin_page_check`).
- [x] The city in the title or description alone is not a match, nor is part
      of a longer word (`test_only_the_location_names_the_city`).
- [x] Turkish letters and case are ignored
      (`test_a_city_matches_in_either_spelling`).
- [x] Hold, title, duplicate, region and `turkiye_confirmed_only` still reject
      an office match (`test_the_other_gates_still_apply`).
- [x] A shared run applies it to the focused track
      (`test_a_focused_placement_keeps_an_office_match`).
- [x] An academic run ignores it
      (`test_an_academic_run_ignores_the_office_cities`).
- [x] `reconsider` reopens a posting rejected before its city was added
      (`test_reconsider_reopens_an_office_match`).
- [x] A value that is not a list of non-blank strings is refused on write and
      fails a run without printing it
      (`test_a_bad_office_cities_value_is_refused`).
- [x] The Settings field saves the cities and keeps the other keys
      (`apps/web/src/features/config/DiscoveryEditor.test.tsx`,
      "the office cities are saved one per line and the other keys are kept").
- [x] Settings does not save a value that is not a list of names as no city
      (`apps/web/src/features/config/DiscoveryEditor.test.tsx`,
      "office cities that are not a list of names are not saved as none").
- [x] A bad value in the file refuses the whole import
      (`test_a_bad_confirmed_only_value_refuses_the_whole_import`).
- [x] A move and a manual add name a bad value and change nothing
      (`test_a_move_and_an_add_name_a_bad_office_cities_value`).
- [x] Settings does not show or save a blank entry as no city
      (`apps/web/src/features/config/DiscoveryEditor.test.tsx`,
      "a blank office city is not shown and saved as no city").
- [x] The order, case and repetition of the cities do not change the policy
      version (`test_the_cities_move_the_policy_version`).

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
