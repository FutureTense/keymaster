import { LitElement, css, html, nothing } from "lit";

import { HomeAssistant } from "./ha_type_stubs";

export const DEFAULT_REMASK_TIMEOUT_MS = 30_000;

export interface KeymasterPinRowConfig {
  type?: string;
  entity: string;
  name?: string;
  icon?: string;
  tap_action?: { action: string };
  hold_action?: { action: string };
  double_tap_action?: { action: string };
  remask_timeout?: number;
}

/**
 * Custom Lovelace entity row for Keymaster PIN text entities.
 *
 * Masks the PIN by default and provides a temporary unmask (eye) toggle
 * restricted to Home Assistant admin users, with automatic re-masking.
 */
export class KeymasterPinRow extends LitElement {
  static properties = {
    hass: { attribute: false },
    _config: { state: true },
    _unmasked: { state: true },
  };

  static styles = css`
    .pin-container {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 4px;
      width: 100%;
      max-width: 180px;
    }
    .pin-input {
      box-sizing: border-box;
      width: 100%;
      min-width: 0;
      height: 36px;
      padding: 0 10px;
      font-family: inherit;
      font-size: var(--ha-font-size-m, 14px);
      color: var(--primary-text-color);
      background-color: var(
        --mdc-text-field-fill-color,
        var(--secondary-background-color, rgba(0, 0, 0, 0.05))
      );
      border: 1px solid var(--divider-color, rgba(0, 0, 0, 0.12));
      border-radius: var(--ha-border-radius-sm, 4px);
      outline: none;
    }
    .pin-input:focus {
      border-color: var(--primary-color);
    }
    .pin-input:disabled {
      opacity: 0.5;
      cursor: default;
    }
    .toggle-btn {
      background: none;
      border: none;
      padding: 4px;
      margin: 0;
      cursor: pointer;
      color: var(--secondary-text-color);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .toggle-btn:hover {
      color: var(--primary-text-color);
    }
    .toggle-btn:disabled {
      opacity: 0.4;
      cursor: default;
    }
  `;

  hass?: HomeAssistant;
  private _config?: KeymasterPinRowConfig;
  private _unmasked = false;
  private _remaskTimer?: ReturnType<typeof setTimeout>;

  public setConfig(config: KeymasterPinRowConfig): void {
    if (!config || !config.entity) {
      throw new Error("Entity is required");
    }
    this._config = { ...config };
  }

  public disconnectedCallback(): void {
    super.disconnectedCallback();
    this._clearRemaskTimer();
    this._unmasked = false;
  }

  private get _isAdmin(): boolean {
    return Boolean(this.hass?.user?.is_admin);
  }

  private _clearRemaskTimer(): void {
    if (this._remaskTimer !== undefined) {
      clearTimeout(this._remaskTimer);
      this._remaskTimer = undefined;
    }
  }

  private _toggleUnmask(): void {
    if (!this._isAdmin) {
      return;
    }
    this._clearRemaskTimer();
    this._unmasked = !this._unmasked;

    if (this._unmasked) {
      const timeout =
        this._config?.remask_timeout ?? DEFAULT_REMASK_TIMEOUT_MS;
      if (timeout > 0) {
        this._remaskTimer = setTimeout(() => {
          this._unmasked = false;
          this._remaskTimer = undefined;
        }, timeout);
      }
    }
  }

  private _handleValueChanged(ev: Event): void {
    if (!this.hass || !this._config) {
      return;
    }
    const target = ev.target as HTMLInputElement;
    const newValue = target.value;
    const stateObj = this.hass.states[this._config.entity];
    if (!stateObj || newValue === stateObj.state) {
      return;
    }
    void this.hass.callService("text", "set_value", {
      entity_id: this._config.entity,
      value: newValue,
    });
  }

  protected render() {
    if (!this.hass || !this._config) {
      return nothing;
    }

    const stateObj = this.hass.states[this._config.entity];
    if (!stateObj) {
      return html`
        <hui-warning>Entity not found: ${this._config.entity}</hui-warning>
      `;
    }

    const unavailable =
      stateObj.state === "unavailable" || stateObj.state === "unknown";
    const value = unavailable ? "" : stateObj.state;
    const isPassword = !(this._isAdmin && this._unmasked);
    const attrs = stateObj.attributes as {
      min?: number;
      max?: number;
      pattern?: string;
    };

    return html`
      <hui-generic-entity-row .hass=${this.hass} .config=${this._config}>
        <div class="pin-container">
          <input
            class="pin-input"
            .value=${value}
            type=${isPassword ? "password" : "text"}
            ?disabled=${unavailable}
            minlength=${attrs.min ?? nothing}
            maxlength=${attrs.max ?? nothing}
            pattern=${attrs.pattern ?? nothing}
            @change=${this._handleValueChanged}
          />
          ${this._isAdmin
            ? html`
                <button
                  type="button"
                  class="toggle-btn"
                  ?disabled=${unavailable}
                  aria-label=${this._unmasked ? "Hide PIN" : "Show PIN"}
                  title=${this._unmasked ? "Hide PIN" : "Show PIN"}
                  @click=${this._toggleUnmask}
                >
                  <ha-icon
                    .icon=${this._unmasked ? "mdi:eye-off" : "mdi:eye"}
                  ></ha-icon>
                </button>
              `
            : nothing}
        </div>
      </hui-generic-entity-row>
    `;
  }
}
