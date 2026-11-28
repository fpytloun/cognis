// The side-thread API contract lives with the Chat v2 types; this module keeps the UI's local names.
export type {
  SideThread,
  SideThreadAnchor,
  SideThreadKind,
  SideThreadStatus,
  SideThreadCreateRequest as CreateExplainRequest,
  SideThreadUpdatedMessage as SideThreadUpdatedEvent,
  SideThreadDeltaMessage as SideThreadDeltaEvent,
} from '$lib/chat-v2/types';
