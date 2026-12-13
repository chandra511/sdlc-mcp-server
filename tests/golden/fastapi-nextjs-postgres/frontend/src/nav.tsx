"use client";
// Links and navigation for the shared pages (Next.js App Router).
import Link from "next/link";
import { useRouter } from "next/navigation";
import type { ReactNode } from "react";

export function AppLink({ to, className, children, ...rest }: { to: string; className?: string; children: ReactNode; "aria-label"?: string }) {
  return (
    <Link href={to} className={className} aria-label={rest["aria-label"]}>
      {children}
    </Link>
  );
}

export function useGo(): (to: string) => void {
  const router = useRouter();
  return (to) => router.push(to);
}
