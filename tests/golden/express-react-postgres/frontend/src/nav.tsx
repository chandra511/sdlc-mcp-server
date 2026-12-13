// Links and navigation for the shared pages (React Router).
import type { ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";

export function AppLink({ to, className, children, ...rest }: { to: string; className?: string; children: ReactNode; "aria-label"?: string }) {
  return (
    <Link to={to} className={className} aria-label={rest["aria-label"]}>
      {children}
    </Link>
  );
}

export function useGo(): (to: string) => void {
  const navigate = useNavigate();
  return (to) => navigate(to);
}
