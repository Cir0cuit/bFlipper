"""Hardware-free test doubles for :mod:`bflipper.flipper` and the code built on it.

* :mod:`bflipper.flipper.testing.fake_flipper`: :class:`FakeFlipper`, a simulated Flipper Zero
  behind a pyserial-like object (USB CDC: CLI and protobuf RPC).
* :mod:`bflipper.flipper.testing.fake_ble`: a fake bleak client and BLE peripheral that put the
  same RPC engine behind the Flipper's GATT serial service (flow-control credits, MTU,
  indications), for :class:`bflipper.flipper.ble.BleTransport`.

Nothing here touches real hardware, and the app never imports this package (it is left out of
the frozen build).
"""
