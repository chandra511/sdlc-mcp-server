"use client";
import { useParams } from "next/navigation";

import { EntityRoute } from "../../components/EntityRoute";
import { screenByRoute } from "../../screens";
import { GuardedScreen } from "../../screens/ScreenPage";
import { EntityListPage } from "../../views/EntityPages";

export default function Page() {
  const params = useParams<{ entity: string }>();
  // a designed screen (e.g. /kitchen) wins over an entity list page
  const screen = screenByRoute(`/${params?.entity ?? ""}`);
  if (screen) return <GuardedScreen screen={screen} />;
  return <EntityRoute op="list" render={(entity) => <EntityListPage entity={entity} />} />;
}
