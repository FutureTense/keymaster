import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HomeAssistant } from "./ha_type_stubs";
import { DEFAULT_REMASK_TIMEOUT_MS, KeymasterPinRow } from "./pin-row";

if (!customElements.get("keymaster-pin-row")) {
  customElements.define("keymaster-pin-row", KeymasterPinRow);
}

function createMockHass(
  overrides: {
    state?: string;
    isAdmin?: boolean;
    includeUser?: boolean;
    includeEntity?: boolean;
  } = {},
): HomeAssistant {
  const {
    state = "1234",
    isAdmin = true,
    includeUser = true,
    includeEntity = true,
  } = overrides;

  return {
    config: {} as HomeAssistant["config"],
    connection: {} as HomeAssistant["connection"],
    resources: {},
    states: includeEntity
      ? {
          "text.front_door_code_slot_1_pin": {
            entity_id: "text.front_door_code_slot_1_pin",
            state,
            attributes: {
              friendly_name: "Code Slot 1: PIN",
              mode: "password",
              min: 4,
              max: 10,
            },
            last_changed: "",
            last_updated: "",
            context: { id: "", parent_id: null, user_id: null },
          },
        }
      : {},
    user: includeUser ? { is_admin: isAdmin } : undefined,
    callService: vi.fn().mockResolvedValue(undefined),
    callWS: vi.fn(),
  };
}

async function mountPinRow(
  hass: HomeAssistant,
  configOverrides: Partial<Parameters<KeymasterPinRow["setConfig"]>[0]> = {},
): Promise<KeymasterPinRow> {
  const el = document.createElement("keymaster-pin-row") as KeymasterPinRow;
  el.setConfig({
    entity: "text.front_door_code_slot_1_pin",
    name: "PIN",
    ...configOverrides,
  });
  el.hass = hass;
  document.body.appendChild(el);
  await el.updateComplete;
  return el;
}

describe("KeymasterPinRow", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.useRealTimers();
  });

  it("throws when entity is missing in setConfig", () => {
    const el = document.createElement("keymaster-pin-row") as KeymasterPinRow;
    expect(() => el.setConfig({ entity: "" })).toThrow("Entity is required");
  });

  it("renders masked by default with toggle button for admin users", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: true }));

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
      value: string;
    };
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement | null;

    expect(textfield).not.toBeNull();
    expect(textfield.type).toBe("password");
    expect(textfield.value).toBe("1234");
    expect(btn).not.toBeNull();
    expect(btn!.getAttribute("aria-label")).toBe("Show PIN");
  });

  it("hides the unmask button for non-admin users", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: false }));

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    const btn = el.shadowRoot!.querySelector("button.toggle-btn");

    expect(textfield.type).toBe("password");
    expect(btn).toBeNull();
  });

  it("hides the unmask button when hass.user is undefined", async () => {
    const el = await mountPinRow(createMockHass({ includeUser: false }));
    expect(el.shadowRoot!.querySelector("button.toggle-btn")).toBeNull();
  });

  it("toggles unmasking and auto-remasks after timeout for admins", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: true }));

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement;

    // Unmask
    btn.click();
    await el.updateComplete;
    expect(textfield.type).toBe("text");
    expect(btn.getAttribute("aria-label")).toBe("Hide PIN");

    // Auto-remask after default timeout
    vi.advanceTimersByTime(DEFAULT_REMASK_TIMEOUT_MS);
    await el.updateComplete;
    expect(textfield.type).toBe("password");
    expect(btn.getAttribute("aria-label")).toBe("Show PIN");
  });

  it("re-masks immediately when toggled a second time", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: true }));
    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement;

    btn.click();
    await el.updateComplete;
    expect(textfield.type).toBe("text");

    btn.click();
    await el.updateComplete;
    expect(textfield.type).toBe("password");
  });

  it("resets unmask state on disconnect", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: true }));
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement;

    btn.click();
    await el.updateComplete;

    el.remove();
    document.body.appendChild(el);
    await el.updateComplete;

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    expect(textfield.type).toBe("password");
  });

  it("calls text.set_value when value changes and skips when unchanged", async () => {
    const hass = createMockHass({ state: "1234" });
    const el = await mountPinRow(hass);

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as HTMLElement & {
      value: string;
    };

    // Unchanged value should not call service
    textfield.value = "1234";
    textfield.dispatchEvent(new Event("change"));
    expect(hass.callService).not.toHaveBeenCalled();

    // Changed value should call text.set_value
    textfield.value = "5678";
    textfield.dispatchEvent(new Event("change"));
    expect(hass.callService).toHaveBeenCalledWith("text", "set_value", {
      entity_id: "text.front_door_code_slot_1_pin",
      value: "5678",
    });
  });

  it("disables controls when entity is unavailable", async () => {
    const el = await mountPinRow(createMockHass({ state: "unavailable" }));

    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      disabled: boolean;
      value: string;
    };
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement;

    expect(textfield.disabled).toBe(true);
    expect(textfield.value).toBe("");
    expect(btn.disabled).toBe(true);
  });

  it("renders hui-warning when entity is not found", async () => {
    const el = await mountPinRow(createMockHass({ includeEntity: false }));

    const warning = el.shadowRoot!.querySelector("hui-warning");
    expect(warning).not.toBeNull();
    expect(warning!.textContent).toContain("text.front_door_code_slot_1_pin");
  });

  it("renders nothing when hass or config is missing", async () => {
    const el = document.createElement("keymaster-pin-row") as KeymasterPinRow;
    document.body.appendChild(el);
    await el.updateComplete;

    expect(el.shadowRoot!.querySelector("hui-generic-entity-row")).toBeNull();
    expect(el.shadowRoot!.querySelector("hui-warning")).toBeNull();
  });

  it("ignores toggleUnmask for non-admin and value change without hass", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: false }));
    const privateEl = el as unknown as {
      _toggleUnmask: () => void;
      _handleValueChanged: (ev: Event) => void;
    };

    privateEl._toggleUnmask();
    await el.updateComplete;
    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    expect(textfield.type).toBe("password");

    el.hass = undefined;
    privateEl._handleValueChanged(new Event("change"));
  });

  it("does not auto-remask when remask_timeout is 0", async () => {
    const el = await mountPinRow(createMockHass({ isAdmin: true }), {
      remask_timeout: 0,
    });
    const textfield = el.shadowRoot!.querySelector("ha-textfield") as unknown as {
      type: string;
    };
    const btn = el.shadowRoot!.querySelector(
      "button.toggle-btn",
    ) as HTMLButtonElement;

    btn.click();
    await el.updateComplete;
    expect(textfield.type).toBe("text");

    vi.advanceTimersByTime(DEFAULT_REMASK_TIMEOUT_MS * 2);
    await el.updateComplete;
    expect(textfield.type).toBe("text");
  });
});
