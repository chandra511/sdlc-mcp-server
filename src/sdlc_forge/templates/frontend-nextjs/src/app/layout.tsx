import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";

import { APP_NAME } from "../app.config";
import "../styles.css";
import "../theme.css";
import { Providers } from "./providers";

// Every response carries a fresh CSP nonce (src/proxy.ts), so pages are rendered per request.
export const dynamic = "force-dynamic";

export const metadata: Metadata = { title: APP_NAME };
export const viewport: Viewport = { colorScheme: "light dark", width: "device-width", initialScale: 1 };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
