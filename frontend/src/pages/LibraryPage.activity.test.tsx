import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ActivityContext } from "../ActivityContext";
import { api } from "../api";
import i18n from "../i18n";
import { LibrariesContext } from "../LibrariesContext";
import { LibraryPage } from "./LibraryPage";

describe("LibraryPage toolbar", () => {
  afterEach(cleanup); // no globals here, so the previous render must be removed by hand
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api, "listSeries").mockResolvedValue([]);
    vi.spyOn(api, "scanLibrary").mockResolvedValue(undefined);
    vi.spyOn(api, "enrichLibrary").mockResolvedValue(undefined);
  });

  function renderPage(refreshSoon: () => void): void {
    render(
      <LibrariesContext.Provider value={{ libraries: [], reload: vi.fn() }}>
        <ActivityContext.Provider value={{ tasks: [], running: false, refreshSoon }}>
          <MemoryRouter initialEntries={["/library/1"]}>
            <Routes>
              <Route path="/library/:id" element={<LibraryPage />} />
            </Routes>
          </MemoryRouter>
        </ActivityContext.Provider>
      </LibrariesContext.Provider>,
    );
  }

  // A scan that finishes between two idle polls (8 s) never showed up anywhere: the
  // buttons have to make the activity indicator and the task list look right away.
  it.each(["library.scan", "library.fetchMetadata"])(
    "asks for an immediate activity refresh after %s",
    async (label) => {
      const refreshSoon = vi.fn();
      renderPage(refreshSoon);
      fireEvent.click(screen.getByRole("button", { name: i18n.t(label) }));
      await waitFor(() => expect(refreshSoon).toHaveBeenCalledTimes(1));
    },
  );
});
