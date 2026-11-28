/** Deterministic FIFO Web Locks fixture shared by independently mounted stores. */
export class TestWebLocks {
  private tails = new Map<string, Promise<void>>();
  private held = new Map<string, number>();

  request<T>(name: string, options: LockOptions, action: (lock: Lock | null) => Promise<T> | T): Promise<T> {
    // As in browsers: with ifAvailable a held lock is not waited for; the callback gets null.
    if (options.ifAvailable && this.held.get(name)) return Promise.resolve().then(() => action(null));
    this.held.set(name, (this.held.get(name) ?? 0) + 1);
    const previous = this.tails.get(name) ?? Promise.resolve();
    let release!: () => void;
    const finished = new Promise<void>((resolve) => { release = resolve; });
    this.tails.set(name, previous.then(() => finished));
    return new Promise<T>((resolve, reject) => {
      let entered = false;
      const abort = () => { if (!entered) reject(options.signal?.reason); };
      if (options.signal?.aborted) reject(options.signal.reason);
      options.signal?.addEventListener('abort', abort, { once: true });
      void previous.then(async () => {
        try {
          options.signal?.removeEventListener('abort', abort);
          if (options.signal?.aborted) { reject(options.signal.reason); return; }
          entered = true;
          resolve(await action({ name, mode: 'exclusive' } as Lock));
        } catch (error) { reject(error); }
        finally { this.held.set(name, (this.held.get(name) ?? 1) - 1); release(); }
      });
    });
  }
}
