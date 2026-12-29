// Map card timers, tied to the card being on the page. A card that leaves the page (another view,
// a closed dialog, an edited dashboard) stops polling and stops renewing its tile token; when it
// comes back it polls again and renews the token at once if it expired meanwhile.
// No Leaflet or DOM here, so it can be tested on its own.

export class CardTimers {
  /**
   * @param {object} opts
   * @param {() => void} opts.poll - called every pollMs while connected
   * @param {() => Promise<unknown>} opts.refreshToken - renews the tile token; rejects on failure
   * @param {number} opts.pollMs
   * @param {number} opts.tokenMs - token renewal period
   * @param {number} [opts.retryMs] - wait after a failed renewal while connected (default tokenMs)
   * @param {() => number} [opts.now]
   * @param {object} [opts.clock] - setInterval/clearInterval/setTimeout/clearTimeout (tests)
   */
  constructor({ poll, refreshToken, pollMs, tokenMs, retryMs = tokenMs, now = () => Date.now(), clock = globalThis }) {
    this.pollFn = poll;
    this.refreshFn = refreshToken;
    this.pollMs = pollMs;
    this.tokenMs = tokenMs;
    this.retryMs = retryMs;
    this.now = now;
    this.clock = clock;
    this.connected = false;
    this.pollTimer = null;
    this.tokenTimer = null;
    this.tokenAt = null; // when the last successful token was received; null before the first one
    this.retryAt = null; // next attempt after a failed renewal (the token is then already stale)
    this.refreshing = false;
  }

  /** True while any timer is scheduled. */
  get active() {
    return this.pollTimer !== null || this.tokenTimer !== null;
  }

  connect() {
    this.connected = true;
    if (this.pollTimer === null) this.pollTimer = this.clock.setInterval(() => this.pollFn(), this.pollMs);
    // A renewal failed before we left: the token is stale, so try again at once.
    if (this.retryAt !== null) this.retryAt = this.now();
    this.scheduleToken();
  }

  disconnect() {
    this.connected = false;
    if (this.pollTimer !== null) this.clock.clearInterval(this.pollTimer);
    this.pollTimer = null;
    this.clearToken();
  }

  /** A token was just received (the first one, or a successful renewal). */
  tokenReceived() {
    this.tokenAt = this.now();
    this.retryAt = null;
    this.scheduleToken();
  }

  clearToken() {
    if (this.tokenTimer !== null) this.clock.clearTimeout(this.tokenTimer);
    this.tokenTimer = null;
  }

  // Renew when the token is tokenMs old (at once if that passed while disconnected), or at the
  // retry time after a failed renewal.
  scheduleToken() {
    this.clearToken();
    if (!this.connected || this.tokenAt === null || this.refreshing) return;
    const due = this.retryAt ?? this.tokenAt + this.tokenMs;
    this.tokenTimer = this.clock.setTimeout(() => {
      this.tokenTimer = null;
      this.renew();
    }, Math.max(0, due - this.now()));
  }

  async renew() {
    this.refreshing = true;
    let ok = false;
    try {
      await this.refreshFn();
      ok = true;
    } catch (_err) {
      // Keep the previous token (and its age); try again later.
    } finally {
      this.refreshing = false;
    }
    if (ok) {
      this.retryAt = null;
      this.tokenReceived();
    } else {
      this.retryAt = this.now() + this.retryMs;
      this.scheduleToken();
    }
  }
}
