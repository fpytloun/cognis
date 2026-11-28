/** Text for a person who may have a disabled account. */
export function userLabel(nameOrEmail: string, disabled: boolean | null | undefined): string {
  return disabled ? `${nameOrEmail} (disabled)` : nameOrEmail;
}
