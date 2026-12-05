"use client";
import { EntityRoute } from "../../../components/EntityRoute";
import { EntityFormPage } from "../../../views/EntityPages";

export default function Page() {
  return <EntityRoute op="create" render={(entity) => <EntityFormPage entity={entity} mode="create" />} />;
}
