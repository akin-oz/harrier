import { useId } from "react";

import { KindFrame } from "./KindFrame";
import { useKindEditor } from "./useKindEditor";
import type { ConfigEntry } from "./useKindEditor";

const COUNT = "apify_scheduled_count";
const CONFIRMED_ONLY = "turkiye_confirmed_only";
const OFFICE_CITIES = "office_cities";

// The bound `harrier.discovery.APIFY_MAX_COUNT` applies where the count is
// read (spec 035). The store accepts any object for this kind and clamps on
// read, so the editor states the bound rather than letting a larger number
// look as though it will be used.
export const APIFY_MIN_COUNT = 1;
export const APIFY_MAX_COUNT = 500;

interface DiscoveryDraft {
  // The value this draft was built from could not be read, so the draft is
  // empty rather than a copy. It stays true if a readable value arrives later,
  // because the draft is not rebuilt then.
  unread: boolean;
  count: string;
  // Only postings confirmed for Türkiye are added (spec 169). Absent is off.
  // Null is a value that is neither true nor false: a run refuses it, so it is
  // never shown or saved as off.
  confirmedOnly: boolean | null;
  // The cities whose hybrid and on-site postings are kept (spec 171), one per
  // line. Null is a value that is not a list of names: a run refuses it, so it
  // is never shown or saved as no city.
  officeCities: string | null;
  // Every other setting, kept as it is. A key beginning with `_` is a note
  // for a reader of the file, not a setting, and `harrier config import`
  // drops it for the same reason.
  others: Record<string, unknown>;
}

function toDraft(value: unknown): DiscoveryDraft {
  const settings =
    typeof value === "object" && value !== null && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  const others: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(settings)) {
    if (key !== COUNT && key !== CONFIRMED_ONLY && key !== OFFICE_CITIES && !key.startsWith("_"))
      others[key] = item;
  }
  const count = settings[COUNT];
  const confirmedOnly = CONFIRMED_ONLY in settings ? settings[CONFIRMED_ONLY] : false;
  return {
    unread: value === null,
    count: typeof count === "number" ? String(count) : "",
    confirmedOnly: typeof confirmedOnly === "boolean" ? confirmedOnly : null,
    officeCities: citiesText(OFFICE_CITIES in settings ? settings[OFFICE_CITIES] : []),
    others,
  };
}

// A name needs a letter, as the service asks: a blank entry shown as no city
// would be dropped by the next save.
function isCityName(item: unknown): item is string {
  return typeof item === "string" && /\p{L}/u.test(item);
}

function citiesText(value: unknown): string | null {
  if (!Array.isArray(value) || !value.every(isCityName)) return null;
  return value.join("\n");
}

function cityNames(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
}

function fromDraft(draft: DiscoveryDraft): unknown {
  const text = draft.count.trim();
  const cities = cityNames(draft.officeCities ?? "");
  return {
    ...draft.others,
    ...(text === "" ? {} : { [COUNT]: Number(text) }),
    ...(draft.confirmedOnly ? { [CONFIRMED_ONLY]: true } : {}),
    ...(cities.length > 0 ? { [OFFICE_CITIES]: cities } : {}),
  };
}

function problem(entry: ConfigEntry, draft: DiscoveryDraft): string | null {
  // The draft of a value that could not be read is empty, so saving it would
  // delete the settings beside the bad one.
  if (entry.error !== null) {
    return "The stored settings could not be read, and saving would replace all of them. Reset to the file first.";
  }
  if (draft.unread) {
    return "The stored settings changed after this page read them. Reload the page before saving.";
  }
  if (draft.confirmedOnly === null) {
    return "The Türkiye setting is neither true nor false. Tick its box for on, or tick and clear it for off.";
  }
  if (draft.officeCities === null) {
    return "The stored cities are not a list of names. Type the cities again, or reset to the file.";
  }
  return countProblem(draft.count);
}

function countProblem(count: string): string | null {
  const text = count.trim();
  if (text === "") return null;
  const value = Number(text);
  if (!Number.isInteger(value) || value < APIFY_MIN_COUNT || value > APIFY_MAX_COUNT) {
    return `The count is a whole number from ${String(APIFY_MIN_COUNT)} to ${String(APIFY_MAX_COUNT)}.`;
  }
  return null;
}

/** The discovery settings: the scheduled Apify count, bounded (spec 035), and
 * whether only postings confirmed for Türkiye are added (spec 169), and the
 * cities whose hybrid and on-site postings are kept (spec 171). */
export function DiscoveryEditor({ entry }: { entry: ConfigEntry }) {
  const fieldId = useId();
  const helpId = useId();
  const confirmedId = useId();
  const confirmedHelpId = useId();
  const citiesId = useId();
  const citiesHelpId = useId();
  const editor = useKindEditor(entry, toDraft, fromDraft);
  const invalid = countProblem(editor.draft.count);
  const blocked = problem(editor.current, editor.draft);
  const kept = Object.keys(editor.draft.others);

  return (
    <KindFrame
      entry={editor.current}
      title="Discovery settings"
      description="How many results a scheduled run asks each LinkedIn search for, and which postings a run adds. An empty count uses the default."
      notice={editor.notice}
      save={editor.save}
      reset={editor.reset}
      blocked={blocked}
    >
      <div className="config-field">
        <label className="config-field__label" htmlFor={fieldId}>
          Scheduled Apify count per search
        </label>
        <input
          id={fieldId}
          className="config-field__number"
          type="number"
          inputMode="numeric"
          min={APIFY_MIN_COUNT}
          max={APIFY_MAX_COUNT}
          step={1}
          value={editor.draft.count}
          aria-invalid={invalid !== null}
          aria-describedby={helpId}
          onChange={(event) => {
            editor.setDraft({ ...editor.draft, count: event.target.value });
          }}
        />
        <span id={helpId} className="config-field__help">
          From {APIFY_MIN_COUNT} to {APIFY_MAX_COUNT}. A larger stored number is cut to{" "}
          {APIFY_MAX_COUNT} when a run reads it.
        </span>
      </div>
      <div className="config-field">
        <label className="config-field__check" htmlFor={confirmedId}>
          <input
            id={confirmedId}
            type="checkbox"
            checked={editor.draft.confirmedOnly === true}
            aria-invalid={editor.draft.confirmedOnly === null}
            aria-describedby={confirmedHelpId}
            onChange={(event) => {
              editor.setDraft({ ...editor.draft, confirmedOnly: event.target.checked });
            }}
          />
          Only add postings confirmed for Türkiye
        </label>
        <span id={confirmedHelpId} className="config-field__help">
          {editor.draft.confirmedOnly === null && "The value in use is not valid. "}
          Confirmed means the posting&apos;s location names Türkiye. It does not say who the
          employer is. Jobs you add by hand are not affected.
        </span>
      </div>
      <div className="config-field">
        <label className="config-field__label" htmlFor={citiesId}>
          Cities where hybrid and on-site jobs are kept
        </label>
        <textarea
          id={citiesId}
          className="config-field__lines"
          rows={3}
          value={editor.draft.officeCities ?? ""}
          aria-invalid={editor.draft.officeCities === null}
          aria-describedby={citiesHelpId}
          onChange={(event) => {
            editor.setDraft({ ...editor.draft, officeCities: event.target.value });
          }}
        />
        <span id={citiesHelpId} className="config-field__help">
          One city per line. Empty keeps remote jobs only. A job counts when its location names the
          city, so a location that names only a district needs its own line.
        </span>
      </div>
      {kept.length > 0 && (
        <p className="config-field__help">Kept as they are: {kept.join(", ")}.</p>
      )}
    </KindFrame>
  );
}
