// Map card timers, tied to the card being on the page. A card that leaves the page (another view,
// a closed dialog, an edited dashboard) stops polling and stops renewing its tile token; when it
// comes back it polls again and renews the token at once if it expired meanwhile.
// No Leaflet or DOM here, so it can be tested on its own.

export class CardTimers {
  /**
   * @param {object} opts
   * @param {() => void} opts.poll - called every pollMs while connected
   * @param {() => Promise<unknown>} opts.refreshToken - renews the tile token (errors are ignored)
   * @param {number} opts.pollMs
   * @param {number} opts.tokenMs - token renewal period
   * @param {() => number} [opts.now]
   * @param {object} [opts.clock] - setInterval/clearInterval/setTimeout/clearTimeout (tests)
   */
  constructor({ poll, refreshToken, pollMs, tokenMs, now = () => Date.now(), clock = globalThis }) {
    this.pollFn = poll;
    this.refreshFn = refreshToken;
    this.pollMs = pollMs;
    this.tokenMs = tokenMs;
    this.now = now;
    this.clock = clock;
    this.connected = false;
    this.pollTimer = null;
    this.tokenTimer = null;
    this.tokenAt = null; // when the current token was received; null before the first one
    this.refreshing = false;
  }

  /** True while any timer is scheduled. */
  get active() {
    return this.pollTimer !== null || this.tokenTimer !== null;
  }

  connect() {
    this.connected = true;
    if (this.pollTimer === null) this.pollTimer = this.clock.setInterval(() => this.pollFn(), this.pollMs);
    this.scheduleToken();
  }

  disconnect() {
    this.connected = false;
    if (this.pollTimer !== null) this.clock.clearInterval(this.pollTimer);
    this.pollTimer = null;
    this.clearToken();
  }

  /** A token was just received (the first one, or a renewal made elsewhere). */
  tokenReceived() {
    this.tokenAt = this.now();
    this.scheduleToken();
  }

  clearToken() {
    if (this.tokenTimer !== null) this.clock.clearTimeout(this.tokenTimer);
    this.tokenTimer = null;
  }

  // Renew when the token is tokenMs old: at once if that time passed while disconnected.
  scheduleToken() {
    this.clearToken();
    if (!this.connected || this.tokenAt === null || this.refreshing) return;
    const delay = Math.max(0, this.tokenAt + this.tokenMs - this.now());
    this.tokenTimer = this.clock.setTimeout(() => {
      this.tokenTimer = null;
      this.renew();
    }, delay);
  }

  async renew() {
    this.refreshing = true;
    try {
      await this.refreshFn();
    } catch (_err) {
      // Keep the previous token and try again a period later.
    } finally {
      this.refreshing = false;
    }
    this.tokenReceived();
  }
}
