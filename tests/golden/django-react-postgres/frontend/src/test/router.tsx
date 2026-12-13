// Puts a component under test inside a router at the given path.
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";

export function TestRouter({ path, children }: { path: string; children: ReactNode }) {
  return <MemoryRouter initialEntries={[path]}>{children}</MemoryRouter>;
}
