import type { ActionFileRef } from './actions';

/** Stream to the action staging adapter with browser upload progress. */
export function uploadActionFile(
  path: string, file: File, progress: (value: number) => void,
  headers: Record<string, string> = {}, signal?: AbortSignal, credentials = true,
): Promise<ActionFileRef> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let timer: ReturnType<typeof setTimeout>;
    const abort = () => xhr.abort();
    const arm = () => { clearTimeout(timer); timer = setTimeout(abort, 60_000); };
    const settle = () => { clearTimeout(timer); signal?.removeEventListener('abort', abort); };
    xhr.open('POST', path);
    xhr.withCredentials = credentials;
    xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
    xhr.upload.onprogress = event => {
      arm();
      if (event.lengthComputable) progress(event.loaded / event.total);
    };
    xhr.onprogress = arm;
    xhr.onload = () => {
      settle();
      let body;
      try { body = JSON.parse(xhr.responseText); } catch { reject(new Error(`Upload failed (${xhr.status}).`)); return; }
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(new Error(body?.detail?.message ?? body?.error?.message ?? `Upload failed (${xhr.status}).`));
      } else { progress(1); resolve(body); }
    };
    xhr.onerror = () => { settle(); reject(new Error('Upload failed. Check your connection and try again.')); };
    xhr.onabort = () => { settle(); reject(new Error('Upload interrupted. Try again.')); };
    if (signal?.aborted) { reject(new Error('Upload cancelled.')); return; }
    signal?.addEventListener('abort', abort, { once: true });
    arm();
    xhr.send(file);
  });
}
