# keymaster

Home Assistant keymaster integration for Z-Wave enabled locks. This integration
allows you to control one (or more) Z-Wave enabled locks that have been added
to your Z-Wave network.  Besides being able to control your lock with
lock/unlock commands, you can also control who may lock/unlock the device using
the lock's front facing keypad.  With the integration you may create multiple
users or slots and each slot (the number depends upon the lock model) has its
own PIN code.

Setting up a lock for the entire family can be accomplished in a matter of
seconds.  Did you just leave town and forgot to turn the stove off?  through
the Home Assistant interface you can create a new PIN instantly and give it to
a neighbor and delete it later.  Do you have house cleaners that come at
specific times?  With the advanced PIN settings you can create a slot that only
unlocks on specific date and time ranges. You may also create slots that allow
a number of entries, after which the lock won't respond to the PIN.

For more information, please see the topic for this package at the [Home
Assistant Community
Forum](https://community.home-assistant.io/t/simplified-zwave-keymaster/126765).

## Lovelace Dashboard

Keymaster includes Lovelace strategies that automatically generate dashboards
for managing your locks. You can create a complete Keymaster dashboard with a
single line of YAML, or add individual lock views to existing dashboards. See
the [Lovelace Configuration](https://github.com/FutureTense/keymaster/wiki/Lovelace-Configuration-Automatic)
wiki page for setup instructions and configuration options.

## Supported Lock Providers

Keymaster supports multiple lock integrations and communication protocols via a
provider abstraction model. Below is the support matrix of features for each
provider:

<!-- markdownlint-disable MD013 -->
| Integration / Platform | Domain | Protocol | Push Updates | Connection Status | Description / Notes |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **[Z-Wave JS](https://www.home-assistant.io/integrations/zwave_js/)** | `zwave_js` | Z-Wave | ✅ | ✅ | Direct node-based lock control with full pin/metadata querying. |
| **[Zigbee2MQTT](https://www.zigbee2mqtt.io/)** | `mqtt` | Zigbee | ✅ | ✅ | MQTT-based control (requires `expose_pin: true` in Z2M config). |
| **[ZHA](https://www.home-assistant.io/integrations/zha/)** | `zha` | Zigbee | ✅ | ✅ | Native HA Zigbee Home Automation integration. |
| **[Schlage WiFi](https://www.home-assistant.io/integrations/schlage/)** | `schlage` | Wi-Fi | ❌ | ✅ | Virtual slot mapping by prefixing tags to code names. |
| **[Local Akuvox](https://github.com/firstof9/ha-local-akuvox)** | `local_akuvox` | LAN | ✅ | ✅ | Virtual slot mapping by tagging door controller user names. |
| **[Matter](https://www.home-assistant.io/integrations/matter/)** | `matter` | Matter | ⏳ | ⏳ | Standardized Matter Lock Cluster PIN credential management. |
| **[Nuki](https://www.home-assistant.io/integrations/nuki/)** | `nuki` | Local API | 🚫 | 🚫 | Nuki Keypad PIN management (Not planned due to lack of hardware for testing). |
| **[Tedee](https://www.home-assistant.io/integrations/tedee/)** | `tedee` | Cloud/Local | 🚫 | 🚫 | Tedee Keypad PIN management (Not planned due to lack of hardware for testing). |
<!-- markdownlint-enable MD013 -->

**Key:**

- ✅ Fully Supported
- ❌ Not Supported
- ⏳ Planned / Work in Progress
- 🚫 Not Planned (due to lack of hardware for testing)

## Installation

Please visit this project's
[Wiki](https://github.com/FutureTense/keymaster/wiki) for the latest
installation and update procedure.

## Zigbee2MQTT Support

Keymaster supports Zigbee locks integrated via Zigbee2MQTT. Because Keymaster
needs to read and write PIN codes directly from the lock, you **must** enable
PIN code exposure in Zigbee2MQTT.

To do this, ensure `expose_pin` is set to `true` in your Zigbee2MQTT settings
for the lock. For example, in your `configuration.yaml` for Zigbee2MQTT:

```yaml
devices:
  '0x000d6f000d6f000d':
    friendly_name: front_door_lock
    expose_pin: true
```

Without this setting, Keymaster will not be able to retrieve or set user codes
on the lock.

## Local Akuvox User Lists

The **Akuvox user list is not paginated** setting defaults to on, including
for existing configurations. It assumes the first response contains every user;
Keymaster does not verify that assumption. Turn it off when the device returns
users in pages. This setting has no effect on other providers. Failed or invalid
reads still fail closed rather than treating slots as vacant.

## Diagnostics

In Home Assistant, open **Settings → Devices & services → Keymaster**, select
the lock's integration entry, and choose **Download diagnostics** from its
menu. The device page can also link to the entry's diagnostics.

Keymaster's snapshot contains the selected lock's status, slot numbers,
occupancy and PIN-presence booleans, schedule flags, and anonymized links to
related locks. It omits PINs, names, credentials, precise access schedules,
remaining-use counts, and raw provider responses. It includes up to 50 recent
failure records with timestamps and controlled reasons. This history starts
when the integration loads, is lost on reload, removal or restart, and is not
an audit log.

Each failure may identify a `step`: `read_codes` (including a user-list
preflight or verification), `delete`, `add`, `update`, or `restore`. A Schlage
add or restore may also have a `detail` of `duplicate_name` or `duplicate_pin`.
Unknown steps and details are `null`. A restore failure still has phase
`rollback` and reason `rollback_failed`. Consecutive failures with different
steps or details are recorded separately.

The slot field `last_code_set_at` is the time the provider last accepted a
command, and `last_accepted_operation` says whether it was `set` or `clear`.
Acceptance is not proof of a physical write. `occupancy_observed_at` marks
the start of the read that last provided trustworthy occupancy for the slot.
`observed_occupied` is `true` for occupied, `false` for vacant, and `null` if
no such read has been observed. `post_write_occupied` uses the same values
but is `null` until a read started after the last accepted command provides
occupancy. An earlier vacancy remains historical; reusing a cache or filling
in an unknown slot during a partial read does not give it a new timestamp.
Zigbee2MQTT state messages and legacy Z-Wave JS ValueDB reads don't reliably
establish freshness, so they don't supply occupancy evidence.
`observed_pin_readable` is `true` or `false` for an occupied slot with a
readable or masked/unavailable PIN, respectively; it is `null` otherwise.
Neither occupancy nor readability means the PIN matches the configured PIN.
The legacy `occupied`, `pin_unreadable`, and `masked` fields still reflect
reconciliation state, which can use cached or inferred values.

These fields are additive to diagnostics schema version `1`. They are
runtime-only and downloads read cached data without refreshing the lock.

Lock states are limited to `locked`, `unlocked`, `locking`, `unlocking`, `open`,
`opening`, `jammed`, `unknown`, and `unavailable`; door states are limited to
`open`, `closed`, `on`, `off`, `unknown`, and `unavailable`. A missing entity or
unrecognized state is reported as `null`, never as a raw vendor value.

Home Assistant adds its own metadata to the download, including an opaque
config-entry identifier in the filename, Keymaster repair-issue metadata for
other entries, timezone, and installed custom-component versions. Review the
download before sharing it.

## Development

See the [fan-out guard architecture](docs/keymaster-fanout-architecture.md) for
coordinator fan-out and Home Assistant event-queue guard details.
