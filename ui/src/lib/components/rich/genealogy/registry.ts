import type { Person } from './genealogy';

/**
 * People already loaded by a document's tree, grid or photos, so a profile can show its header at
 * once while its own details load. Keyed by the document's live context; nothing is fetched here.
 */
const registries = new WeakMap<object, Map<string, Person>>();

export function rememberPeople(owner: object | undefined, people: Iterable<Person>): void {
  if (!owner) return;
  const registry = registries.get(owner) ?? new Map<string, Person>();
  for (const person of people) registry.set(person.id, person);
  registries.set(owner, registry);
}

export function knownPerson(owner: object | undefined, id: string): Person | undefined {
  return owner ? registries.get(owner)?.get(id) : undefined;
}
