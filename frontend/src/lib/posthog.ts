import type { PostHog } from "posthog-js";
import { isLikelyJobScraper } from "../utils/botCheck";

const token = import.meta.env.VITE_POSTHOG_PROJECT_TOKEN;
const host = import.meta.env.VITE_POSTHOG_HOST || "https://us.i.posthog.com";

let client: PostHog | null = null;
let started = false;
const queued: Array<(ph: PostHog) => void> = [];

export function initPostHog() {
  if (!token || started || isLikelyJobScraper()) return;
  started = true;
  void import("posthog-js").then(({ default: posthog }) => {
    posthog.init(token, {
      api_host: host,
      defaults: "2026-08-30",
      person_profiles: "identified_only",
      respect_dnt: true,
      session_recording: {
        maskAllInputs: true,
        maskTextSelector: ".ph-no-capture, .settings-key-raw",
        blockSelector: ".ph-no-capture, .settings-key-raw",
        streamNetworkBody: false,
      },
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

export function optOutAnalytics() {
  withClient(ph => ph.opt_out_capturing());
}

export function optInAnalytics() {
  withClient(ph => ph.opt_in_capturing());
}

export function getAnalyticsOptOut(): boolean | null {
  if (!token || !client) return null;
  return client.has_opted_out_capturing();
}
