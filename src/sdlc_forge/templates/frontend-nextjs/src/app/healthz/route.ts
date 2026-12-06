// Health probes go to the backend, so a live page never hides a dead API.
import { forward } from "@/lib/backend";

export const dynamic = "force-dynamic";

export function GET(request: Request): Promise<Response> {
  return forward(request, "/healthz");
}
