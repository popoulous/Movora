import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, type Task } from "../api";
import { useTaskActivity } from "./useTaskActivity";

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe("useTaskActivity", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("keeps a single poll chain when a press lands while a poll is in flight", async () => {
    const pending: Array<{ resolve: (value: Task[]) => void }> = [];
    const listTasks = vi.spyOn(api, "listTasks").mockImplementation(() => {
      const next = deferred<Task[]>();
      pending.push(next);
      return next.promise;
    });
    const { result } = renderHook(() => useTaskActivity(true));
    expect(listTasks).toHaveBeenCalledTimes(1); // the first poll, still in flight

    act(() => result.current.refreshSoon()); // a button press meanwhile
    expect(listTasks).toHaveBeenCalledTimes(2);

    // Both answers arrive: only the latest poll may schedule the next one.
    await act(async () => {
      pending[0].resolve([]);
      pending[1].resolve([]);
    });
    await act(async () => {
      vi.advanceTimersByTime(1600); // one fast-poll interval
    });
    expect(listTasks).toHaveBeenCalledTimes(3); // one more request, not two
  });

  it("shows activity at once after a press, before the server answers", () => {
    vi.spyOn(api, "listTasks").mockImplementation(() => new Promise(() => undefined));
    const { result } = renderHook(() => useTaskActivity(true));
    expect(result.current.running).toBe(false);
    act(() => result.current.refreshSoon());
    expect(result.current.running).toBe(true);
  });
});
