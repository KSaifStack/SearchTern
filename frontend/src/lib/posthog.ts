import type { PostHog } from "posthog-js";

const token = import.meta.env.VITE_POSTHOG_PROJECT_TOKEN;
const host = import.meta.env.VITE_POSTHOG_HOST || "https://us.i.posthog.com";

let client: PostHog | null = null;
let started = false;
const queued: Array<(ph: PostHog) => void> = [];

export function initPostHog() {
  if (!token || started) return;
  started = true;
  void import("posthog-js").then(({ default: posthog }) => {
    posthog.init(token, {
      api_host: host,
      defaults: "2026-08-30",
      person_profiles: "identified_only",
    });
    client = posthog;
    for (const fn of queued.splice(0)) fn(posthog);
  });
}

function withClient(fn: (ph: PostHog) => void) {
  if (!token) return;
  if (client) fn(client);
  else queued.push(fn);
}

export function captureEvent(event: string, properties?: Record<string, unknown>) {
  withClient(ph => ph.capture(event, properties));
}

export function identifyUser(userId: string) {
  withClient(ph => ph.identify(userId));
}

export function resetAnalyticsUser() {
  withClient(ph => ph.reset());
}
