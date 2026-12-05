"use client";
import { EntityRoute } from "../../components/EntityRoute";
import { EntityListPage } from "../../views/EntityPages";

export default function Page() {
  return <EntityRoute op="list" render={(entity) => <EntityListPage entity={entity} />} />;
}
