# Magnetic keyboard cover: pogo link, Bluetooth pairing and battery reporting

中文版：[docs/KEYBOARD.md](KEYBOARD.md)

The stock OnePlus Pad 2 Pro magnetic keyboard cover (`KA030`) works directly over the pogo pins when attached and wirelessly over Bluetooth (BLE HID) when detached. `erhai-device-support` keeps both paths consistent and automates Bluetooth provisioning and pairing.

## Capabilities and dependencies

| Capability | Provider | Notes |
|---|---|---|
| Keyboard & touchpad input, lid touch inhibit | Kernel `oneplus-pogo-keyboard` + `erhai-cover.service` | Works over the pogo UART while attached; inhibits touch and pen input while the cover is closed. |
| Bluetooth Esc remap and clickpad quirk | `erhai-device-support` (`99-erhai-pogo-esc.hwdb`, `31-erhai-pogo-keyboard.quirks`) | Maps `AC Back` to `Esc` and enables click-and-drag on the Bluetooth touchpad path. |
| Host Bluetooth MAC provisioning and pairing | Kernel [yzddmr6/linux-sm8750#51](https://github.com/yzddmr6/linux-sm8750/pull/51) + `erhai-cover-bt.service` | Reads `ble_mac`, writes the tablet's `hci0` address to `host_bt_mac` (`0x3a/0x0d`), and pairs/trusts the cover through BlueZ when Bluetooth is powered on. |
| Cover battery level and charging state | Kernel [yzddmr6/linux-sm8750#51](https://github.com/yzddmr6/linux-sm8750/pull/51) + UPower | Parses `0x3b/0x0e` and registers a device-scoped `power_supply` (`oneplus-pogo-keyboard`, `scope=Device`) surfaced automatically by UPower. |

## How `erhai-cover-bt` works

`erhai-cover-bt.service` follows `bluetooth.service` (`PartOf=bluetooth.service`, `WantedBy=bluetooth.service`) and is strictly event-driven with no background polling:

1. **Pogo uevents**: listens on netlink for `serial` events from `oneplus-pogo-keyboard` (attach, detach, swap, MCU restart, and first post-resume `0x2f` confirmation) and reads `/sys/bus/serial/drivers/oneplus-pogo-keyboard/*/ble_mac`.
2. **Host MAC provisioning**: reads the primary BlueZ adapter (`hci0`) `Address` and writes it to `host_bt_mac` once per attach/swap/restart/post-resume confirmation. This runs even when Bluetooth is powered off and never powers the radio on behind the user's back.
3. **Direct LE Public pairing and trust**: runs only while the adapter is powered on. Because the `KA030` cover does not emit General Discoverable advertisements while docked, the daemon initiates direct LE Public pairing over the kernel Bluetooth management socket (`HCI_CHANNEL_CONTROL`, `MGMT_OP_PAIR_DEVICE`) and falls back to bounded BlueZ discovery if unavailable (45-second total window), then sets `Trusted=True` and connects on detach. An already paired and trusted cover does not trigger scanning or forced connections while docked, and manual disconnects are respected.
4. **Graceful fallback**: on kernels without `ble_mac`/`host_bt_mac` or with a battery-less pogo-only cover (`ble_mac` empty), `erhai-cover-bt` idles quietly without errors or impact on typing or suspend.

## Diagnostics

```sh
# Check service status and logs (default logs never print device MAC addresses)
systemctl status erhai-cover-bt.service
journalctl -u erhai-cover-bt.service -b

# Verify kernel sysfs and UPower battery exposure (requires linux-sm8750#51)
ls -l /sys/bus/serial/drivers/oneplus-pogo-keyboard/*/ble_mac
upower -i /org/freedesktop/UPower/devices/battery_oneplus_pogo_keyboard
```
