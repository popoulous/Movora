import { useCallback, useEffect, useRef, useState } from "react";

import { api, type Task } from "../api";

const FAST_MS = 1500; // while something runs, or right after a button queued work
const IDLE_MS = 8000;
const VIEWER_MS = 10000;
const BOOST_MS = 30000; // how long a button press keeps the fast rhythm
const OPTIMISTIC_MS = 12000; // how long the indicator shows before the server confirms

export interface TaskActivity {
  tasks: Task[];
  running: boolean;
  /** Work was just queued: show it at once and poll fast for a while. */
  refreshSoon: () => void;
}

/** Activity polling. An admin gets the full task list (fast while anything runs, so the
 *  cancel buttons stay current); a viewer only a busy flag — no task details or paths.
 *
 *  Exactly one poll chain runs at a time. Each poll is numbered, and only the latest one
 *  may schedule the next: a press while a request is in flight used to let the old answer
 *  and the new poll each start a timer, doubling the polling from then on. */
export function useTaskActivity(isAdmin: boolean): TaskActivity {
  const [tasks, setTasks] = useState<Task[]>([]);
  const [busy, setBusy] = useState(false);
  const [optimistic, setOptimistic] = useState(false);
  const boostUntil = useRef(0);
  const pollNow = useRef<() => void>(() => undefined);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let latest = 0;
    const schedule = (poll: () => void, ms: number): void => {
      clearTimeout(timer);
      timer = setTimeout(poll, ms);
    };
    const tick = (): void => {
      const mine = ++latest;
      const current = (): boolean => active && mine === latest;
      if (isAdmin) {
        api
          .listTasks()
          .then((next) => {
            if (!current()) return;
            setTasks(next);
            const isBusy = next.some(
              (task) => task.status === "running" || task.status === "pending",
            );
            if (isBusy) setOptimistic(false);
            const fast = isBusy || Date.now() < boostUntil.current;
            schedule(tick, fast ? FAST_MS : IDLE_MS);
          })
          .catch(() => {
            if (current()) schedule(tick, IDLE_MS);
          });
      } else {
        api
          .tasksBusy()
          .then((isBusy) => {
            if (current()) setBusy(isBusy);
          })
          .catch(() => undefined)
          .finally(() => {
            if (current()) schedule(tick, VIEWER_MS);
          });
      }
    };
    pollNow.current = () => {
      clearTimeout(timer);
      tick();
    };
    tick();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [isAdmin]);

  const refreshSoon = useCallback(() => {
    boostUntil.current = Date.now() + BOOST_MS;
    setOptimistic(true);
    pollNow.current();
    window.setTimeout(() => setOptimistic(false), OPTIMISTIC_MS);
  }, []);

  const running =
    optimistic ||
    busy ||
    tasks.some((task) => task.status === "running" || task.status === "pending");

  return { tasks, running, refreshSoon };
}
