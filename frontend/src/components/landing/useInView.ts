import { useEffect, useRef, useState } from "react";
import { getSecondsUntilNextHour } from "../../services/internshipmanager";

// The landing preview uses the same clock as the real board, so the countdown
// is never a made-up number.
export function useRefreshCountdown() {
  const [seconds, setSeconds] = useState(() => getSecondsUntilNextHour());
  useEffect(() => {
    const id = window.setInterval(() => setSeconds(getSecondsUntilNextHour()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(Math.floor(seconds / 60))}:${pad(seconds % 60)}`;
}

// One-shot in-view trigger for the landing demos: reveal animations and demo
// auto-play should start when the visitor actually reaches the section.
export function useInView<T extends HTMLElement>(rootMargin = "-15% 0px") {
  const ref = useRef<T>(null);
  // Without observers the demo should simply render as already revealed.
  const [inView, setInView] = useState(() => typeof IntersectionObserver === "undefined");

  useEffect(() => {
    const node = ref.current;
    if (!node || inView) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [inView, rootMargin]);

  return { ref, inView };
}

export const prefersReducedMotion = () =>
  typeof window !== "undefined" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;
