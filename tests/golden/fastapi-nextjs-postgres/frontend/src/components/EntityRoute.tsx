"use client";
// Resolves the [entity] route segment to the generated entity metadata and guards the operation.
import { notFound, useParams } from "next/navigation";
import type { ReactNode } from "react";

import { ENTITIES } from "../entities";
import type { Entity, EntityApi, OpName } from "../meta";
import { RequireAuth } from "./ui";

const API_KEY: Record<OpName, keyof EntityApi> = { list: "list", get: "get", create: "create", update: "update", delete: "remove" };

export function EntityRoute({ op, render }: { op: OpName; render: (entity: Entity, id: string) => ReactNode }) {
  const params = useParams<{ entity: string; id?: string }>();
  const entity = ENTITIES.find((e) => e.route === `/${params?.entity ?? ""}`);
  if (!entity || !entity.api[API_KEY[op]]) notFound();
  const page = render(entity, decodeURIComponent(params?.id ?? ""));
  return entity.ops[op]?.auth ? <RequireAuth>{page}</RequireAuth> : <>{page}</>;
}
