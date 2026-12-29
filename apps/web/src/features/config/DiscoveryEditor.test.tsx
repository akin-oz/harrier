import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";

import { stubApi } from "../../shared/testing/stubApi";
import { DiscoveryEditor } from "./DiscoveryEditor";
import type { ConfigEntry } from "./useKindEditor";

/** The discovery settings, with the Apify count bounded (specs 035, 096). */

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const FROM_FILE: ConfigEntry = {
  kind: "discovery",
  value: { _comment: "a note for a reader", apify_scheduled_count: 40, other_setting: true },
  source: "file",
  updated_at: null,
  error: null,
};

function renderDiscovery(entry: ConfigEntry = FROM_FILE) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DiscoveryEditor entry={entry} />
    </QueryClientProvider>,
  );
}

test("a count outside the bound is not sent, and says why", async () => {
  const calls = stubApi(() => undefined);
  renderDiscovery();
  const user = userEvent.setup();
  const field = screen.getByLabelText("Scheduled Apify count per search");
  await user.clear(field);
  await user.type(field, "501");
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  expect(screen.getByText("The count is a whole number from 1 to 500.")).toBeDefined();
  expect(field.getAttribute("aria-invalid")).toBe("true");
  expect(calls.some((call) => call.method === "PUT")).toBe(false);
});

test("a count inside the bound saves, keeping every other setting and dropping notes", async () => {
  const calls = stubApi((call) =>
    call.method === "PUT"
      ? {
          status: 200,
          body: { ...FROM_FILE, source: "store", value: (call.body as { value: unknown }).value },
        }
      : undefined,
  );
  renderDiscovery();
  expect(screen.getByText("Kept as they are: other_setting.")).toBeDefined();
  const user = userEvent.setup();
  const field = screen.getByLabelText("Scheduled Apify count per search");
  await user.clear(field);
  await user.type(field, "500");
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { other_setting: true, apify_scheduled_count: 500 },
  });
});

test("the confirmed-only checkbox saves the setting and keeps the other keys", async () => {
  const calls = stubApi((call) =>
    call.method === "PUT"
      ? {
          status: 200,
          body: { ...FROM_FILE, source: "store", value: (call.body as { value: unknown }).value },
        }
      : undefined,
  );
  renderDiscovery();
  const user = userEvent.setup();
  const box = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "Only add postings confirmed for Türkiye",
  });
  expect(box.checked).toBe(false);
  await user.click(box);
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { other_setting: true, apify_scheduled_count: 40, turkiye_confirmed_only: true },
  });
});

test("clearing a stored confirmed-only setting turns it off", async () => {
  const calls = stubApi((call) =>
    call.method === "PUT"
      ? {
          status: 200,
          body: { ...FROM_FILE, source: "store", value: (call.body as { value: unknown }).value },
        }
      : undefined,
  );
  renderDiscovery({
    ...FROM_FILE,
    source: "store",
    value: { apify_scheduled_count: 40, turkiye_confirmed_only: true },
  });
  const user = userEvent.setup();
  const box = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "Only add postings confirmed for Türkiye",
  });
  expect(box.checked).toBe(true);
  await user.click(box);
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { apify_scheduled_count: 40 },
  });
});

test("a confirmed-only value that is not a boolean is not saved as off", async () => {
  const calls = stubApi((call) =>
    call.method === "PUT"
      ? {
          status: 200,
          body: { ...FROM_FILE, source: "store", value: (call.body as { value: unknown }).value },
        }
      : undefined,
  );
  renderDiscovery({
    ...FROM_FILE,
    value: { apify_scheduled_count: 40, turkiye_confirmed_only: "true" },
  });
  const user = userEvent.setup();
  const save = screen.getByRole("button", { name: "Save discovery settings" });
  await user.click(save);
  expect(screen.getByText(/neither true nor false/)).toBeDefined();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);

  // Off is a choice the owner makes: tick, then clear.
  const box = screen.getByRole("checkbox", { name: "Only add postings confirmed for Türkiye" });
  expect(box.getAttribute("aria-invalid")).toBe("true");
  await user.click(box);
  await user.click(box);
  await user.click(save);
  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { apify_scheduled_count: 40 },
  });
});

test("settings that could not be read are not replaced by a save", async () => {
  const calls = stubApi(() => undefined);
  renderDiscovery({
    ...FROM_FILE,
    source: "store",
    value: null,
    error: "discovery.turkiye_confirmed_only must be true or false, got str",
  });
  const user = userEvent.setup();
  await user.click(
    screen.getByRole("checkbox", { name: "Only add postings confirmed for Türkiye" }),
  );
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  expect(screen.getByText(/saving would replace all of them/)).toBeDefined();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);
});

test("a draft built from unreadable settings is not saved over a later readable value", async () => {
  const calls = stubApi(() => undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const editor = (entry: ConfigEntry) => (
    <QueryClientProvider client={client}>
      <DiscoveryEditor entry={entry} />
    </QueryClientProvider>
  );
  const view = render(
    editor({ ...FROM_FILE, source: "store", value: null, error: "not valid JSON" }),
  );
  // The row was corrected elsewhere, and a refetch brings it.
  view.rerender(
    editor({
      ...FROM_FILE,
      source: "store",
      value: { apify_scheduled_count: 40, turkiye_confirmed_only: true },
    }),
  );
  await userEvent.setup().click(screen.getByRole("button", { name: "Save discovery settings" }));

  expect(screen.getByText(/Reload the page before saving/)).toBeDefined();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);
});

const CITIES = "Cities where hybrid and on-site jobs are kept";

function saving() {
  return stubApi((call) =>
    call.method === "PUT"
      ? {
          status: 200,
          body: { ...FROM_FILE, source: "store", value: (call.body as { value: unknown }).value },
        }
      : undefined,
  );
}

test("the office cities are saved one per line and the other keys are kept", async () => {
  const calls = saving();
  renderDiscovery({
    ...FROM_FILE,
    value: { other_setting: true, turkiye_confirmed_only: true, office_cities: ["Izmir"] },
  });
  const user = userEvent.setup();
  const field = screen.getByLabelText<HTMLTextAreaElement>(CITIES);
  expect(field.value).toBe("Izmir");
  await user.type(field, "{enter}{enter}  Ankara ");
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: {
      other_setting: true,
      turkiye_confirmed_only: true,
      office_cities: ["Izmir", "Ankara"],
    },
  });
});

test("clearing the office cities removes the setting", async () => {
  const calls = saving();
  renderDiscovery({
    ...FROM_FILE,
    value: { apify_scheduled_count: 40, office_cities: ["Izmir"] },
  });
  const user = userEvent.setup();
  await user.clear(screen.getByLabelText(CITIES));
  await user.click(screen.getByRole("button", { name: "Save discovery settings" }));

  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { apify_scheduled_count: 40 },
  });
});

test("a blank office city is not shown and saved as no city", async () => {
  const calls = saving();
  renderDiscovery({ ...FROM_FILE, value: { office_cities: ["  "] } });
  await userEvent.setup().click(screen.getByRole("button", { name: "Save discovery settings" }));
  expect(screen.getByText(/not a list of names/)).toBeDefined();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);
});

test("office cities that are not a list of names are not saved as none", async () => {
  const calls = saving();
  renderDiscovery({
    ...FROM_FILE,
    value: { apify_scheduled_count: 40, office_cities: "Izmir" },
  });
  const user = userEvent.setup();
  const save = screen.getByRole("button", { name: "Save discovery settings" });
  await user.click(save);
  expect(screen.getByText(/not a list of names/)).toBeDefined();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);

  await user.type(screen.getByLabelText(CITIES), "Izmir");
  await user.click(save);
  await screen.findByText("Saved to the store.");
  expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
    value: { apify_scheduled_count: 40, office_cities: ["Izmir"] },
  });
});
