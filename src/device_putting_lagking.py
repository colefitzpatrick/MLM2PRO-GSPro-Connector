# LagKing putting input for the GSPro connector. Slots in next to
# DevicePuttingWebcam and DevicePuttingExPutt — same DevicePuttingBase
# contract, same `shot → gspro_connection` wiring. The actual BLE work
# lives in WorkerDeviceLagKing.

from PySide6.QtWidgets import QMessageBox

from src.device_putting_base import DevicePuttingBase
from src.log_message import LogMessageTypes, LogMessageSystems
from src.worker_device_lagking import WorkerDeviceLagKing


class DevicePuttingLagKing(DevicePuttingBase):

    def __init__(self, main_window):
        DevicePuttingBase.__init__(self, main_window)
        self.device_worker = WorkerDeviceLagKing(
            putting_settings=self.main_window.putting_settings,
        )
        self.setup()

    # Putting-system-label colors. Red = not connected (default for
    # LagKing, since BLE link isn't established at startup). Yellow =
    # actively scanning / connecting / subscribing. Green = subscribed
    # and ready to forward putts. The default behavior in putting.py
    # paints LagKing green just because it's the selected system; we
    # override that here to reflect real BLE state.
    COLOR_DISCONNECTED = 'red'
    COLOR_CONNECTING = '#d4a017'  # yellow / amber
    COLOR_CONNECTED = 'green'

    def setup_device_thread(self):
        super().setup_device_thread()
        self.device_worker.status.connect(self._on_status)
        self.device_worker.connected.connect(self._on_connected)
        self.device_worker.disconnected.connect(self._on_disconnected)
        # Until the bleak worker reports back, paint the label red so the
        # user isn't misled by the default 'green = system selected' color.
        self._set_label_color(self.COLOR_DISCONNECTED)

    def _set_label_color(self, color: str) -> None:
        try:
            self.main_window.putting_system_label.setStyleSheet(
                f'QLabel {{ background-color : {color}; color : white; }}'
            )
        except Exception:
            pass

    def _on_status(self, action: str, detail: str) -> None:
        # Surface BLE-side status updates in the log window for visibility,
        # and reflect connecting-states with a yellow label.
        self.main_window.log_message(
            LogMessageTypes.LOGS,
            LogMessageSystems.CONNECTOR,
            f'LagKing: {action} {detail}',
        )
        # Treat "I'm trying to get to ready" status events as yellow.
        # "Subscribed" is the green-light moment — but `connected` signal
        # already covers that. Disconnect/error status events are not
        # color-mapped here; the disconnected signal handles those.
        if action in ('Scanning', 'Found', 'Connecting', 'Subscribe retry'):
            self._set_label_color(self.COLOR_CONNECTING)

    def _on_connected(self, msg: str) -> None:
        self.main_window.log_message(
            LogMessageTypes.LOG_WINDOW,
            LogMessageSystems.CONNECTOR,
            f'LagKing connected: {msg}',
        )
        self._set_label_color(self.COLOR_CONNECTED)

    def _on_disconnected(self, msg: str) -> None:
        self.main_window.log_message(
            LogMessageTypes.LOG_WINDOW,
            LogMessageSystems.CONNECTOR,
            f'LagKing disconnected: {msg}',
        )
        self._set_label_color(self.COLOR_DISCONNECTED)

    def device_worker_error(self, error):
        msg = format(error[0]) if isinstance(error, tuple) and error else format(error)
        self.main_window.log_message(
            LogMessageTypes.LOGS, LogMessageSystems.CONNECTOR, f'LagKing error: {msg}'
        )
        QMessageBox.warning(self.main_window, 'LagKing Error', msg)
        self.stop()
