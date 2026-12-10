import { api } from '$lib/api/client';

type Revision = { id: string; revision: number };

/** The revision a document link opens: the newest one the reader may read, or revision `rev`. */
export async function documentRevisionRef(id: string, rev: string | null): Promise<string> {
  const wanted = rev === null ? null : Number(rev);
  if (wanted !== null && !(Number.isInteger(wanted) && wanted > 0)) throw new Error('Unknown revision.');
  let revisions: Revision[];
  if (id.startsWith('dlv_')) {
    revisions = (await api.deliverables.revisions(id)).revisions.map((entry) => ({ id: entry.deliverable_id, revision: entry.revision }));
  } else if (id.startsWith('art_')) {
    revisions = (await api.artifacts.revisions(id)).revisions.map((entry) => ({ id: entry.artifact_id, revision: entry.revision }));
  } else {
    throw new Error('Unknown resource type.');
  }
  // The listed revisions are the ones this reader may open; the lineage head may not be.
  const found = wanted === null
    ? revisions.reduce<Revision | null>((newest, entry) => (!newest || entry.revision > newest.revision ? entry : newest), null)
    : revisions.find((entry) => entry.revision === wanted);
  if (!found) throw new Error(wanted === null ? 'Document unavailable.' : `Revision ${wanted} is unavailable.`);
  return found.id;
}
