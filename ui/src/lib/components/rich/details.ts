export interface ArtifactDetail {
  name: string; format: string; pinned: boolean | null;
  artifact_id: string | null; filename: string | null;
  revision: number | null; changed_at: string | null;
}
export interface RichDetails {
  data: ArtifactDetail[]; media: ArtifactDetail[]; size_bytes: number;
  can_view_source: boolean; source: string | null;
  errors: Record<string, string>;
}
