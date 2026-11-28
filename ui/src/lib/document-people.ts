/** Human document access and public links both follow the document's newest revision. */
export interface DocumentPersonGrant {
  principal_email: string;
  allow_comments: boolean;
  allow_actions: boolean;
  version: number;
  revoked: boolean;
  principal_disabled?: boolean;
}
export interface DocumentPeople {
  kind: 'artifact' | 'deliverable';
  lineage_id: string;
  items: DocumentPersonGrant[];
}
export interface DocumentPersonRequest {
  allow_actions?: boolean;
  principal_email: string;
  expected_version: number;
  allow_comments: boolean;
  revoked: boolean;
}
