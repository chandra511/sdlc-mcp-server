// next/navigation and next/link are replaced in src/test/setup.ts, so no router is needed.
import type { ReactNode } from "react";

export function TestRouter({ children }: { path: string; children: ReactNode }) {
  return <>{children}</>;
}
