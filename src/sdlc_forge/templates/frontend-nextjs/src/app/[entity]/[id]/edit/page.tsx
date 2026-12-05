"use client";
import { EntityRoute } from "../../../../components/EntityRoute";
import { EntityFormPage } from "../../../../views/EntityPages";

export default function Page() {
  return <EntityRoute op="update" render={(entity, id) => <EntityFormPage entity={entity} mode="edit" id={id} />} />;
}
