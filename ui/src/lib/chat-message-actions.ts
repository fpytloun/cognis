export const forkAssistantMessageContext = Symbol('fork-assistant-message');

export type ForkAssistantMessage = (
  sourceSessionId: string,
  sourceSeq: number
) => Promise<void>;

export const failedUserMessageActionsContext = Symbol('failed-user-message-actions');

export interface FailedUserMessageActions {
  enabled(clientMessageId: string): boolean;
  retry(clientMessageId: string): Promise<void>;
  discard(clientMessageId: string): Promise<void>;
  /** Drop the attachments that failed to upload and send the rest. */
  sendWithoutFailed(clientMessageId: string): Promise<void>;
}
