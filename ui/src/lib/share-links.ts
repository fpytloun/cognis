/** The shareable in-app link to a document: it opens the newest revision for the reader. */
export function documentLink(id: string): string {
  return `/d/${encodeURIComponent(id)}`;
}

// Links created before short tokens carry `<share id>.<secret>` and still open at /feedback.
const SHORT_TOKEN = /^[0-9A-Za-z]{22}$/;

/** The public comment link for a share token, optionally opening one page of the document. */
export function publicCommentLink(origin: string, token: string, page = ''): string {
  if (SHORT_TOKEN.test(token)) return `${origin}/s/${token}${page ? `#${page}` : ''}`;
  return `${origin}/feedback#${encodeURIComponent(token)}${page ? `/${page}` : ''}`;
}
