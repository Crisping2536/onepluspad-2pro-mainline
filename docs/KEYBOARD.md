# 磁吸键盘盖：触点连接、蓝牙配对与电量上报

English version: [docs/KEYBOARD.en.md](KEYBOARD.en.md)

OnePlus Pad 2 Pro 原厂磁吸键盘盖（`KA030`）支持通过机身 Pogo 触点直连使用，也支持取下后通过蓝牙（BLE HID）无线使用。`erhai-device-support` 配套提供触点/蓝牙行为统一与自动配对集成。

## 能力与依赖

| 能力 | 提供层 | 说明 |
|---|---|---|
| 键盘与触控板输入、合盖防误触 | 内核 `oneplus-pogo-keyboard` + `erhai-cover.service` | 吸附时经 Pogo 串口工作；合盖时屏蔽触摸与手写笔输入。 |
| 蓝牙 Esc 键与点击板（Clickpad） | `erhai-device-support`（`99-erhai-pogo-esc.hwdb`、`31-erhai-pogo-keyboard.quirks`） | 蓝牙模式下同样将 `AC Back` 映射为 `Esc` 并支持触控板按住拖动。 |
| 触点下发主机蓝牙地址与自动配对 | 内核 [yzddmr6/linux-sm8750#51](https://github.com/yzddmr6/linux-sm8750/pull/51) + `erhai-cover-bt.service` | 吸附后读取 `ble_mac`，通过 `host_bt_mac`（`0x3a/0x0d`）下发平板 `hci0` 蓝牙地址，并在蓝牙开启时通过 BlueZ 完成配对与信任。 |
| 键盘盖电量与充放电状态 | 内核 [yzddmr6/linux-sm8750#51](https://github.com/yzddmr6/linux-sm8750/pull/51) + UPower | 驱动解析 `0x3b/0x0e` 并注册设备级 `power_supply`（`oneplus-pogo-keyboard`，`scope=Device`），由 UPower 自动呈现在桌面电源信息中。 |

## `erhai-cover-bt` 工作方式

`erhai-cover-bt.service` 随 `bluetooth.service` 启动（`PartOf=bluetooth.service`、`WantedBy=bluetooth.service`），完全事件驱动、无后台轮询：

1. **监听触点事件**：通过 netlink 监听 `oneplus-pogo-keyboard` 的 `serial` uevent（附着、分离、热换壳、MCU 重启或休眠唤醒首次 `0x2f` 确认），并读取 `/sys/bus/serial/drivers/oneplus-pogo-keyboard/*/ble_mac`。
2. **下发主机蓝牙地址**：读取 BlueZ 主适配器（`hci0`）的 `Address` 并写入 `host_bt_mac`。即使蓝牙处于关闭状态也会完成地址下发，且绝不会擅自开启蓝牙开关。
3. **免扫描直连配对与信任**：仅在蓝牙已开启时执行。由于 `KA030` 吸附时不发可被通用扫描发现的广播，守护进程优先通过内核蓝牙管理套接字（`HCI_CHANNEL_CONTROL`、`MGMT_OP_PAIR_DEVICE`）发起 LE Public 直连配对，并在不可用或失败时回退到限时 BlueZ 扫描（总窗口上限 45 秒），随后写入 `Trusted=True` 并在分离时连接；已配对且已信任的键盘在吸附状态下不会发起扫描或抢连，超时或用户手动断开后不会反复重连。
4. **旧内核与无电池键盘盖兼容**：当当前内核未提供 `ble_mac`/`host_bt_mac`，或接入的是无电池 Pogo-only 键盘盖（`ble_mac` 为空）时，`erhai-cover-bt` 静默待机，不报错也不影响正常打字与休眠。

## 排查命令

```sh
# 查看服务状态与日志（默认日志不输出设备 MAC 地址）
systemctl status erhai-cover-bt.service
journalctl -u erhai-cover-bt.service -b

# 查看内核是否提供 ble_mac 与 power_supply（需包含 linux-sm8750#51）
ls -l /sys/bus/serial/drivers/oneplus-pogo-keyboard/*/ble_mac
upower -i /org/freedesktop/UPower/devices/battery_oneplus_pogo_keyboard
```
