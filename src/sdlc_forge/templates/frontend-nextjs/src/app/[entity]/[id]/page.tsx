"use client";
import { EntityRoute } from "../../../components/EntityRoute";
import { EntityDetailPage } from "../../../views/EntityPages";

export default function Page() {
  return <EntityRoute op="get" render={(entity, id) => <EntityDetailPage key={id} entity={entity} id={id} />} />;
}
