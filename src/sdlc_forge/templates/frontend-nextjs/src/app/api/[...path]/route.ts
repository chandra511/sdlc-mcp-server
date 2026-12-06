// /api/* goes to the backend unchanged.
import { forward } from "@/lib/backend";

export const dynamic = "force-dynamic";

function handle(request: Request): Promise<Response> {
  return forward(request);
}

export { handle as DELETE, handle as GET, handle as OPTIONS, handle as PATCH, handle as POST, handle as PUT };
