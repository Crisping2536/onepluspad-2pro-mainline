#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Tests for erhai-cover-bt daemon logic, privacy hygiene, and packaging."""
import errno
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / 'packaging/erhai-device-support'
SCRIPT = PACKAGE / 'tree/usr/libexec/erhai-cover-bt'
UNIT = PACKAGE / 'tree/usr/lib/systemd/system/erhai-cover-bt.service'


def load_module():
    loader = importlib.machinery.SourceFileLoader('erhai_cover_bt', str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeVariant:
    def __init__(self, sig, val):
        self.sig = sig
        self.val = val

    def unpack(self):
        return (self.val,)


class FakeCancellable:
    def __init__(self):
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class FakeGio:
    class DBusCallFlags:
        NONE = 0

    Cancellable = FakeCancellable


class FakeGLib:
    SOURCE_REMOVE = False
    Variant = FakeVariant

    def __init__(self):
        self.next_id = 1
        self.idles = {}
        self.timeouts = {}

    def idle_add(self, fn):
        sid = self.next_id
        self.next_id += 1
        self.idles[sid] = fn
        return sid

    def timeout_add_seconds(self, sec, fn):
        sid = self.next_id
        self.next_id += 1
        self.timeouts[sid] = (sec, fn)
        return sid

    def source_remove(self, sid):
        self.idles.pop(sid, None)
        self.timeouts.pop(sid, None)

    def drain_idles(self):
        while self.idles:
            sid, fn = next(iter(self.idles.items()))
            self.idles.pop(sid)
            fn()


class FakeBus:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []
        self.callbacks = []

    def call_sync(self, owner, path, iface, method, args, reply, flags, timeout, cancel):
        assert method == 'GetManagedObjects'
        return FakeVariant('a{oa{sa{sv}}}', self.objects)

    def call(self, owner, path, iface, method, args, reply, flags, timeout, cancel, cb=None):
        self.calls.append((path, iface, method, args))
        if cb is not None:
            self.callbacks.append((cb, method))

    def call_finish(self, result):
        if isinstance(result, Exception):
            raise result
        return result

    def complete_last(self, result=None):
        cb, _ = self.callbacks.pop()
        cb(self, result)


class CoverBluetoothTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def make_sysfs(self, root, ble_mac='', create_ble=True, create_host=True):
        dev = root / 'serial0-0'
        dev.mkdir(parents=True, exist_ok=True)
        if create_ble:
            (dev / 'ble_mac').write_text(ble_mac, encoding='ascii')
        if create_host:
            (dev / 'host_bt_mac').write_text('', encoding='ascii')
        return dev

    def test_read_cover_sysfs_variants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(self.mod.read_cover_sysfs(root / 'missing'), ('absent', None, ''))
            dev = self.make_sysfs(root, ble_mac='', create_ble=False)
            self.assertEqual(self.mod.read_cover_sysfs(root), ('absent', None, ''))
            (dev / 'ble_mac').write_text('', encoding='ascii')
            self.assertEqual(self.mod.read_cover_sysfs(root), ('empty', dev, ''))
            (dev / 'ble_mac').write_text('00:00:00:00:00:00\n', encoding='ascii')
            self.assertEqual(self.mod.read_cover_sysfs(root), ('empty', dev, ''))
            (dev / 'ble_mac').write_text('FF:FF:FF:FF:FF:FF\n', encoding='ascii')
            self.assertEqual(self.mod.read_cover_sysfs(root), ('empty', dev, ''))
            (dev / 'ble_mac').write_text('AA:BB:CC:DD:EE:FF\n', encoding='ascii')
            self.assertEqual(self.mod.read_cover_sysfs(root), ('attached', dev, 'AA:BB:CC:DD:EE:FF'))

    def test_ble_mac_read_oserror_does_not_trigger_false_detach(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:01\n')
            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
                '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01': {self.mod.DEVICE: {
                    'Adapter': '/org/bluez/hci0',
                    'Address': 'AA:BB:CC:DD:EE:01',
                    'Paired': True,
                    'Trusted': True,
                    'Connected': False,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            stderr = io.StringIO()
            with mock.patch.object(Path, 'read_text', side_effect=OSError(errno.EIO, 'io')), \
                    mock.patch('sys.stderr', stderr):
                daemon.serial_event()
                glib.drain_idles()
            self.assertEqual(bus.calls, [])
            self.assertEqual(daemon.attached_mac, 'AA:BB:CC:DD:EE:01')
            self.assertNotIn('AA:BB:CC:DD:EE:01', stderr.getvalue())

    def test_serial_event_filter_ignores_unrelated_devices(self):
        daemon = self.mod.CoverBluetooth(FakeBus({}), FakeGLib(), FakeGio, Path('/nonexistent'))
        self.assertTrue(daemon.is_relevant_serial_event('oneplus-pogo-keyboard', 'serial0-0'))
        self.assertFalse(daemon.is_relevant_serial_event('hci_qca', 'serial1-0'))
        self.assertFalse(daemon.is_relevant_serial_event(None, 'serial1-0'))
        daemon.bound_sysname = 'serial0-0'
        self.assertTrue(daemon.is_relevant_serial_event(None, 'serial0-0'))
        self.assertFalse(daemon.is_relevant_serial_event(None, 'serial1-0'))

    def test_start_discovery_in_progress_recovers_when_external_scan_ends(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:03\n')
            bus = FakeBus({'/org/bluez/hci0': {self.mod.ADAPTER: {
                'Address': '11:22:33:44:55:66', 'Powered': True,
            }}})
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['StartDiscovery'])
            bus.complete_last(RuntimeError('org.bluez.Error.InProgress'))
            self.assertEqual(daemon.discovery, '')
            self.assertFalse(daemon.exhausted)
            self.assertEqual([c[2] for c in bus.calls], ['StartDiscovery'])

            # When the external client ends discovery, PropertiesChanged
            # (Discovering->False) triggers bluez_event and cleanly starts ours.
            daemon.bluez_event(bus, ':1.1', '/org/bluez/hci0', self.mod.PROPS, 'PropertiesChanged', None)
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['StartDiscovery', 'StartDiscovery'])
            bus.complete_last()
            self.assertEqual(daemon.discovery, '/org/bluez/hci0')

    def test_provision_host_mac_and_privacy(self):
        with tempfile.TemporaryDirectory() as td:
            dev = self.make_sysfs(Path(td), ble_mac='AA:BB:CC:DD:EE:FF\n')
            self.assertEqual(
                self.mod.provision_host_mac(dev, 'C1:22:33:44:55:66'),
                'ok',
            )
            self.assertEqual(
                (dev / 'host_bt_mac').read_text(encoding='ascii'),
                'C1:22:33:44:55:66\n',
            )
            for err_no, expected in [
                (errno.EAGAIN, 'retry_later'),
                (errno.EOPNOTSUPP, 'unsupported'),
                (errno.ENODEV, 'unsupported'),
                (errno.ENOENT, 'unsupported'),
                (errno.EPROTO, 'error'),
            ]:
                stderr = io.StringIO()
                with mock.patch.object(Path, 'write_text', side_effect=OSError(err_no, 'fail')):
                    with mock.patch('sys.stderr', stderr):
                        res = self.mod.provision_host_mac(dev, 'C1:22:33:44:55:66')
                self.assertEqual(res, expected)
                self.assertNotIn('C1:22:33:44:55:66', stderr.getvalue())

    def test_older_kernel_idles_silently(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.make_sysfs(root, create_ble=False, create_host=False)
            bus = FakeBus({'/org/bluez/hci0': {self.mod.ADAPTER: {
                'Address': '11:22:33:44:55:66', 'Powered': True,
            }}})
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual(bus.calls, [])

    def test_adapter_powered_off_still_provisions_without_scanning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:01\n')
            bus = FakeBus({'/org/bluez/hci0': {self.mod.ADAPTER: {
                'Address': '11:22:33:44:55:66', 'Powered': False,
            }}})
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual(
                (dev / 'host_bt_mac').read_text(encoding='ascii'),
                '11:22:33:44:55:66\n',
            )
            self.assertEqual(bus.calls, [])

    def test_docked_already_paired_trusted_does_not_scan_or_connect(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:01\n')
            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
                '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01': {self.mod.DEVICE: {
                    'Adapter': '/org/bluez/hci0',
                    'Address': 'AA:BB:CC:DD:EE:01',
                    'Paired': True,
                    'Trusted': True,
                    'Connected': False,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual(
                (dev / 'host_bt_mac').read_text(encoding='ascii'),
                '11:22:33:44:55:66\n',
            )
            self.assertEqual(bus.calls, [])
            self.assertTrue(daemon.exhausted)

    def test_transient_suspend_ble_mac_empty_does_not_false_detach(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:01\n')
            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
                '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01': {self.mod.DEVICE: {
                    'Adapter': '/org/bluez/hci0',
                    'Address': 'AA:BB:CC:DD:EE:01',
                    'Paired': True,
                    'Trusted': True,
                    'Connected': False,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            (dev / 'ble_mac').write_text('', encoding='ascii')
            daemon.bluez_event(bus, ':1.1', '/', self.mod.PROPS, 'PropertiesChanged', None)
            glib.drain_idles()
            self.assertEqual(bus.calls, [])
            self.assertEqual(daemon.attached_mac, 'AA:BB:CC:DD:EE:01')

            daemon.serial_event()
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['Connect'])

    def test_detach_pair_trust_connect_sequence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = self.make_sysfs(root, ble_mac='AA:BB:CC:DD:EE:02\n')
            dev_path = '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_02'
            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['StartDiscovery'])
            bus.complete_last()
            self.assertEqual(daemon.discovery, '/org/bluez/hci0')
            glib.drain_idles()

            (dev / 'ble_mac').write_text('', encoding='ascii')
            objects[dev_path] = {self.mod.DEVICE: {
                'Adapter': '/org/bluez/hci0',
                'Address': 'AA:BB:CC:DD:EE:02',
                'Paired': False,
                'Trusted': False,
                'Connected': False,
            }}
            daemon.serial_event()
            glib.drain_idles()
            self.assertEqual(bus.calls[-1][2], 'Pair')
            objects[dev_path][self.mod.DEVICE]['Paired'] = True
            bus.complete_last()
            glib.drain_idles()
            self.assertEqual(bus.calls[-1][2], 'Set')
            objects[dev_path][self.mod.DEVICE]['Trusted'] = True
            bus.complete_last()
            glib.drain_idles()
            self.assertEqual(bus.calls[-1][2], 'Connect')
            objects[dev_path][self.mod.DEVICE]['Connected'] = True
            bus.complete_last()
            glib.drain_idles()
            self.assertTrue(daemon.exhausted)


class CoverBluetoothPackagingTest(unittest.TestCase):
    def test_systemd_unit_hardening_and_ordering(self):
        unit = UNIT.read_text(encoding='utf-8')
        self.assertIn('After=bluetooth.service systemd-udevd.service', unit)
        self.assertIn('PartOf=bluetooth.service', unit)
        self.assertIn('WantedBy=bluetooth.service', unit)
        self.assertIn('ExecStart=/usr/libexec/erhai-cover-bt', unit)
        self.assertIn('CapabilityBoundingSet=CAP_NET_ADMIN', unit)
        self.assertIn('RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_BLUETOOTH', unit)
        self.assertIn('ProtectSystem=strict', unit)
        self.assertIn('NoNewPrivileges=yes', unit)

    def test_maintainer_scripts_manage_erhai_cover_bt_unit(self):
        postinst = (PACKAGE / 'postinst').read_text(encoding='utf-8')
        prerm = (PACKAGE / 'prerm').read_text(encoding='utf-8')
        postrm = (PACKAGE / 'postrm').read_text(encoding='utf-8')
        self.assertIn('COVER_BT_UNIT=erhai-cover-bt.service', postinst)
        self.assertIn('$COVER_BT_UNIT', postinst)
        self.assertIn('systemctl is-active --quiet bluetooth.service', postinst)
        self.assertIn('erhai-cover-bt.service', prerm)
        self.assertIn('COVER_BT_UNIT=erhai-cover-bt.service', postrm)
        self.assertIn('$COVER_BT_UNIT', postrm)



class FakeMgmtPairer:
    def __init__(self, allow_start=True):
        self.allow_start = allow_start
        self.active = False
        self.started = []
        self.cancelled = 0
        self.cb = None

    def start(self, hci_index, mac, on_complete):
        self.started.append((hci_index, mac))
        if not self.allow_start:
            return False
        self.active = True
        self.cb = on_complete
        return True

    def finish(self, status):
        self.active = False
        cb = self.cb
        self.cb = None
        if cb:
            cb(status)

    def cancel(self):
        if self.active:
            self.cancelled += 1
        self.active = False
        self.cb = None


class FakeMgmtSocket:
    def __init__(self, replies=None):
        self.sent = []
        self.replies = list(replies or [])
        self.closed = False

    def fileno(self):
        return 42

    def send(self, data):
        self.sent.append(data)
        return len(data)

    def recv(self, _n):
        if not self.replies:
            raise BlockingIOError()
        return self.replies.pop(0)

    def close(self):
        self.closed = True


class FakeGLibUnix:
    def __init__(self):
        self.watches = {}
        self.next_id = 100

    def fd_add_full(self, _prio, fd, _cond, cb):
        wid = self.next_id
        self.next_id += 1
        self.watches[wid] = (fd, cb)
        return wid


class MgmtPairTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_mgmt_wire_framing_and_reply_parsing(self):
        import struct
        self.assertEqual(self.mod.adapter_index_from_path('/org/bluez/hci0'), 0)
        self.assertEqual(self.mod.adapter_index_from_path('/org/bluez/hci12'), 12)
        self.assertIsNone(self.mod.adapter_index_from_path('/org/bluez/bad'))

        pkt = self.mod.build_mgmt_pair_cmd(0, 'AA:BB:CC:DD:EE:FF')
        op, idx, plen, addr, atype, iocap = struct.unpack('<HHH6sBB', pkt)
        self.assertEqual((op, idx, plen, atype, iocap), (0x0019, 0, 8, 1, 3))
        self.assertEqual(addr, bytes([0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA]))

        cpkt = self.mod.build_mgmt_cancel_pair_cmd(0, 'AA:BB:CC:DD:EE:FF')
        cop, cidx, cplen, caddr, catype = struct.unpack('<HHH6sB', cpkt)
        self.assertEqual((cop, cidx, cplen, catype), (0x001A, 0, 7, 1))
        self.assertEqual(caddr, addr)

        # Command Complete for PAIR_DEVICE -> returns status
        ev_ok = struct.pack('<HHHHB', 0x0001, 0, 3, 0x0019, 0x00)
        self.assertEqual(self.mod.parse_mgmt_pair_reply(ev_ok, 0), 0x00)
        self.assertIsNone(self.mod.parse_mgmt_pair_reply(ev_ok, 1))
        # Command Status 0x00 (pending) -> None; non-zero -> error status
        ev_pend = struct.pack('<HHHHB', 0x0002, 0, 3, 0x0019, 0x00)
        self.assertIsNone(self.mod.parse_mgmt_pair_reply(ev_pend, 0))
        ev_err = struct.pack('<HHHHB', 0x0002, 0, 3, 0x0019, 0x13)
        self.assertEqual(self.mod.parse_mgmt_pair_reply(ev_err, 0), 0x13)

    def test_mgmt_pairer_direct_le_public_flow_without_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = root / 'serial0-0'
            dev.mkdir()
            (dev / 'ble_mac').write_text('AA:BB:CC:DD:EE:05\n', encoding='ascii')
            (dev / 'host_bt_mac').write_text('', encoding='ascii')

            dev_path = '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_05'
            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            pairer = FakeMgmtPairer(allow_start=True)
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root, mgmt_pairer=pairer)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()

            # Direct LE Public mgmt pair started; NO StartDiscovery issued.
            self.assertEqual(pairer.started, [(0, 'AA:BB:CC:DD:EE:05')])
            self.assertEqual(bus.calls, [])

            # Mgmt pair succeeds before BlueZ emits InterfacesAdded -> still no StartDiscovery.
            pairer.finish(0x00)
            glib.drain_idles()
            self.assertEqual(bus.calls, [])

            # BlueZ registers the paired device -> daemon sets Trusted=True and finishes.
            objects[dev_path] = {self.mod.DEVICE: {
                'Adapter': '/org/bluez/hci0',
                'Address': 'AA:BB:CC:DD:EE:05',
                'Paired': True,
                'Trusted': False,
                'Connected': True,
            }}
            daemon.bluez_event(bus, ':1.1', '/', self.mod.OBJ_MGR, 'InterfacesAdded', None)
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['Set'])
            objects[dev_path][self.mod.DEVICE]['Trusted'] = True
            bus.complete_last()
            glib.drain_idles()
            self.assertTrue(daemon.exhausted)

    def test_mgmt_pairer_unavailable_falls_back_to_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev = root / 'serial0-0'
            dev.mkdir()
            (dev / 'ble_mac').write_text('AA:BB:CC:DD:EE:06\n', encoding='ascii')
            (dev / 'host_bt_mac').write_text('', encoding='ascii')

            objects = {
                '/org/bluez/hci0': {self.mod.ADAPTER: {
                    'Address': '11:22:33:44:55:66', 'Powered': True,
                }},
            }
            bus = FakeBus(objects)
            glib = FakeGLib()
            pairer = FakeMgmtPairer(allow_start=False)
            daemon = self.mod.CoverBluetooth(bus, glib, FakeGio, root, mgmt_pairer=pairer)
            daemon.appeared(bus, self.mod.BLUEZ, ':1.1')
            glib.drain_idles()
            self.assertEqual([c[2] for c in bus.calls], ['StartDiscovery'])

    def test_mgmt_pairer_socket_lifecycle_and_cancel(self):
        import struct
        glib = FakeGLib()
        glib.PRIORITY_DEFAULT = 0
        glib.SOURCE_CONTINUE = True
        glib.IOCondition = type('IOC', (), {'IN': 1})
        glib_unix = FakeGLibUnix()
        ev_ok = struct.pack('<HHHHB', 0x0001, 0, 3, 0x0019, 0x00)
        sock = FakeMgmtSocket(replies=[ev_ok])
        pairer = self.mod.MgmtPairer(glib, glib_unix, socket_factory=lambda: sock)
        results = []
        self.assertTrue(pairer.start(0, 'AA:BB:CC:DD:EE:07', results.append))
        self.assertTrue(pairer.active)
        self.assertEqual(len(sock.sent), 1)
        _, cb = next(iter(glib_unix.watches.values()))
        cb(42, 1)
        self.assertEqual(results, [0x00])
        self.assertFalse(pairer.active)
        self.assertTrue(sock.closed)

        # Cancel sends MGMT_OP_CANCEL_PAIR_DEVICE and closes socket.
        sock2 = FakeMgmtSocket()
        pairer2 = self.mod.MgmtPairer(glib, glib_unix, socket_factory=lambda: sock2)
        self.assertTrue(pairer2.start(0, 'AA:BB:CC:DD:EE:07', results.append))
        pairer2.cancel()
        self.assertEqual(len(sock2.sent), 2)
        self.assertEqual(struct.unpack_from('<H', sock2.sent[1], 0)[0], 0x001A)
        self.assertTrue(sock2.closed)


if __name__ == '__main__':
    unittest.main()
