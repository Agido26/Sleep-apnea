import queue
from datetime import datetime
import numpy as np
from collections import deque
from PyQt6.QtCore import QObject, pyqtSignal, QThread
from Data.ecg_serial.ecg_serial_receiver import ECGSerialReader
from scipy.signal import find_peaks, butter, filtfilt, lfilter, lfilter_zi


class ECGPeakDetector(QThread):
    """Thread 2: Peak detection, RR, and HRV extraction"""
    # Emits: (bpm, x_peaks_ui, y_peaks_ui, rr_intervals_ms)
    analysis_results = pyqtSignal(int, list, list, list)

    def __init__(self, sample_rate=250):
        super().__init__()
        self.sample_rate = sample_rate
        self.data_queue = queue.Queue()
        self.is_running = True
        self.absolute_sample_count = 0
        self.last_peak_absolute_time = 0
        self.last_valid_rr = None
        self.rejected_in_row = 0
        self.recent_rr = deque(maxlen=5)

    def add_buffer(self, raw_buffer, smoothed_buffer):
        self.data_queue.put((raw_buffer, smoothed_buffer))

    def run(self):
        while self.is_running:
            try:
                raw_buffer, smoothed_buffer = self.data_queue.get(timeout=1)
                self._process_buffer(raw_buffer, smoothed_buffer)
            except queue.Empty:
                continue

    def _process_buffer(self, raw_buffer, smoothed_buffer):
        raw_data = np.array(raw_buffer)
        smoothed_data = np.array(smoothed_buffer)

        filtered_data = self._butter_bandpass_filter(raw_data, 0.5, 40.0, self.sample_rate)
        
        # التعديل الجديد: استخدام الإحصاء المتين لحساب العتبة
        median_val = np.median(filtered_data)
        # حساب الانحراف المطلق للوسيط (MAD)
        mad = np.median(np.abs(filtered_data - median_val))
        
        # إذا كان الإشارة مستقرة جداً (مدى ضعيف)، نضع حداً أدنى للعتبة لمنع التقاط الضجيج
        if mad < 10: 
            threshold = median_val + 50
        else:
            # العتبة = الوسيط + 4 أضعاف انحراف الوسيط المطلق
            threshold = median_val + (4.0 * mad)

        # A beat must also reach 40% of the R-peak height, so T waves are not counted
        threshold = max(threshold, median_val + 0.4 * (np.percentile(filtered_data, 99.5) - median_val))

        min_distance = int(self.sample_rate * 0.4)
        peaks, _ = find_peaks(filtered_data, height=threshold, distance=min_distance)

        # Each call brings 1 second of NEW samples; the window overlaps the previous one
        self.absolute_sample_count += self.sample_rate
        window_start = self.absolute_sample_count - len(raw_data)

        # Count every beat only once. Beats in the last 0.2 s wait for the next call.
        limit = len(raw_data) - int(self.sample_rate * 0.2)
        new_peaks = [int(p) + window_start for p in peaks
                     if p < limit and int(p) + window_start >= self.last_peak_absolute_time + min_distance]
        rr_intervals_ms = self._calculate_rr_intervals(new_peaks)
        self.recent_rr.extend(rr_intervals_ms)
        bpm = self._calculate_bpm(list(self.recent_rr)) if len(peaks) else 0
        x_indices, y_values = self._map_ecg_peaks_to_ui(peaks, smoothed_data, len(raw_data))
        self.analysis_results.emit(bpm, x_indices, y_values, rr_intervals_ms)

    def _calculate_rr_intervals(self, new_peaks):
        rr_intervals_ms = []
        for peak in new_peaks:
            if self.last_peak_absolute_time > 0:
                rr_ms = (peak - self.last_peak_absolute_time) / self.sample_rate * 1000.0
                if 300 < rr_ms < 2000:
                    jump = (self.last_valid_rr is not None and
                            abs(rr_ms - self.last_valid_rr) / self.last_valid_rr > 0.35)
                    if jump and self.rejected_in_row < 3:
                        self.rejected_in_row += 1  # probably noise
                    else:
                        rr_intervals_ms.append(rr_ms)
                        self.last_valid_rr = rr_ms
                        self.rejected_in_row = 0
            self.last_peak_absolute_time = peak
        return rr_intervals_ms

    def _calculate_bpm(self, rr_intervals_ms):
        if not rr_intervals_ms:
            return 0
        # Average the last 5 beats (or fewer if we don't have 5 yet)
        recent_rrs = rr_intervals_ms[-5:]
        avg_rr_sec = (sum(recent_rrs) / len(recent_rrs)) / 1000.0
        return int(60 / avg_rr_sec)

    def _map_ecg_peaks_to_ui(self, peaks, smoothed_data, buffer_len):
        # بدلاً من حساب موقع معقد، نحسب فقط: كم عينة مرت منذ حدوث هذه القمة؟
        samples_ago = [buffer_len - p for p in peaks]
        y_values = [int(smoothed_data[p]) for p in peaks]
        return samples_ago, y_values

    def _butter_bandpass_filter(self, data, lowcut, highcut, fs, order=3):
        nyquist = 0.5 * fs
        low = lowcut / nyquist
        high = highcut / nyquist
        b, a = butter(order, [low, high], btype='band')
        return filtfilt(b, a, data)

    def stop(self):
        self.is_running = False
        self.wait()


class ECGService(QObject):
    """
    Coordinates threads and calculates the Apnea Index.

    NEW: emits `apnea_event_occurred(dict)` whenever the state machine
    CONFIRMS an event. The dict carries the clinical details; consumers:
      - SessionRecorder -> builds the session record
      - VoiceAlerter    -> spoken warning
    The dashboard keeps using apnea_warning_triggered for its label.
    """
    live_chunk_ready = pyqtSignal(list)
    bpm_updated = pyqtSignal(int)
    rr_updated = pyqtSignal(list)
    hrv_updated = pyqtSignal(float)
    peaks_detected = pyqtSignal(list, list)
    apnea_warning_triggered = pyqtSignal(bool, str)
    apnea_event_count_updated = pyqtSignal(int)
    sensor_status_changed = pyqtSignal(bool, str)
    # NEW ------------------------------------------------------
    apnea_event_occurred = pyqtSignal(dict)
    # ----------------------------------------------------------

    def __init__(self, port="COM9", baudrate=115200, sample_rate=250):
        super().__init__()
        self.sample_rate = sample_rate
        nyquist = 0.5 * self.sample_rate
        self.live_b, self.live_a = butter(2, [0.5 / nyquist, 40.0 / nyquist], btype='band')
        self.live_zi = lfilter_zi(self.live_b, self.live_a)
        self.is_first_chunk = True
        self._live_buffer = []
        self._chunk_size = 10

        self.rr_history = deque(maxlen=150)
        self.baseline_rmssd = deque(maxlen=60)
        self.ai_history = deque(maxlen=60)
        self.consecutive_apnea_windows = 0
        self.apnea_event_count = 0
        self.apnea_cooldown = 0

        self.reader = ECGSerialReader(port=port, baudrate=baudrate, sample_rate=self.sample_rate)
        self.peak_detector = ECGPeakDetector(sample_rate=self.sample_rate)
        self.peak_detector.start()

        self.reader.new_chunk_ready.connect(self._process_live_chunk)
        self.reader.buffer_updated.connect(self.peak_detector.add_buffer)
        self.peak_detector.analysis_results.connect(self._handle_analysis_results)
        self.reader.leads_off_detected.connect(self._handle_leads_off)
        self.reader.connection_error.connect(self._handle_connection_error)

    def start_monitoring(self):
        """Starts monitoring and resets all state for a new session."""
        # 1. Reset Filter State
        self.is_first_chunk = True
        self._live_buffer = []
        
        # 2. Reset HRV & Apnea State
        self.rr_history.clear()
        self.baseline_rmssd.clear()
        self.ai_history.clear()
        self.consecutive_apnea_windows = 0
        self.apnea_cooldown = 0
        self.apnea_event_count = 0
        
        # 3. Reset Peak Detector State (Crucial for new session)
        self.peak_detector.absolute_sample_count = 0
        self.peak_detector.last_peak_absolute_time = 0
        self.peak_detector.last_valid_rr = None
        self.peak_detector.rejected_in_row = 0
        self.peak_detector.recent_rr.clear()
        
        # 4. Restart threads if they are not running
        if not self.peak_detector.isRunning():
            self.peak_detector.is_running = True  # needed for a second session
            self.peak_detector.start()
        if not self.reader.isRunning():
            self.reader.start()

    def stop_monitoring(self):
        if self.reader.isRunning():
            self.reader.stop()
        if self.peak_detector.isRunning():
            self.peak_detector.stop()

    def _process_live_chunk(self, chunk: list):
        if self.is_first_chunk:
            self.live_zi = self.live_zi * chunk[0]
            self.is_first_chunk = False
        filtered_chunk, self.live_zi = lfilter(self.live_b, self.live_a, chunk, zi=self.live_zi)
        clean_chunk = [int(val + 512) for val in filtered_chunk]
        self.live_chunk_ready.emit(clean_chunk)

    def _handle_analysis_results(self, bpm, x_peaks, y_peaks, rr_intervals_ms):
        self.bpm_updated.emit(bpm)
        self.rr_updated.emit(rr_intervals_ms)
        self.peaks_detected.emit(x_peaks, y_peaks)

        if rr_intervals_ms:
            self._process_rr_for_hrv(rr_intervals_ms)

    def _process_rr_for_hrv(self, rr_intervals_ms):
        for rr in rr_intervals_ms:
            self.rr_history.append(rr)
        if len(self.rr_history) >= 40:
            self._evaluate_apnea_index()

    def _clean_rr_series(self, raw_rr_list):
        if len(raw_rr_list) < 5:
            return raw_rr_list
        med_rr = np.median(raw_rr_list)
        clean_rr = []
        for rr in raw_rr_list:
            # Relaxed bounds: allow within 30% of median (was 20%)
            if 0.7 * med_rr <= rr <= 1.3 * med_rr:
                # Removed the harsh 25% step-to-step restriction
                clean_rr.append(rr)
        return clean_rr if len(clean_rr) >= 10 else list(raw_rr_list)

    def _calculate_hrv_features(self, rr_list):
        clean_rr = self._clean_rr_series(rr_list)
        rmssd = self._calculate_rmssd(clean_rr)
        sdrr = self._calculate_sdrr(clean_rr)
        return rmssd, sdrr

    def _evaluate_apnea_index(self):
        current_rr = list(self.rr_history)
        rmssd_t, sdrr_t = self._calculate_hrv_features(current_rr)
        self.hrv_updated.emit(round(rmssd_t, 1))

        if rmssd_t == 0 or sdrr_t == 0:
            return

        if len(self.baseline_rmssd) < 10:
            self.baseline_rmssd.append(rmssd_t)
            return

        normal_rmssd = np.median(self.baseline_rmssd)
        drop_ratio = rmssd_t / normal_rmssd if normal_rmssd > 0 else 1.0

        # الكود الجديد لحماية خط الأساس من الانخفاضات والارتفاعات الشاذة:
        # نقبل فقط القيم التي تقع بين 75% و 130% من الطبيعي
        if 0.75 <= drop_ratio <= 1.30:
            self.baseline_rmssd.append(rmssd_t)
            
        self._run_simplified_state_machine(drop_ratio, rmssd_t, normal_rmssd)

    def _run_simplified_state_machine(self, drop_ratio, current_rmssd, normal_rmssd):
        is_apnea_suspected = drop_ratio < 0.65

        if self.apnea_cooldown > 0:
            self.apnea_cooldown -= 1
            if not is_apnea_suspected:
                self.consecutive_apnea_windows = 0
            return

        if is_apnea_suspected:
            self.consecutive_apnea_windows += 1
        else:
            self.consecutive_apnea_windows = 0

        if self.consecutive_apnea_windows >= 2:
            self.apnea_event_count += 1
            msg = f"⚠️ Apnea Event! (HRV dropped from {int(normal_rmssd)} to {int(current_rmssd)})"
            self.apnea_warning_triggered.emit(True, msg)
            self.apnea_event_count_updated.emit(self.apnea_event_count)
            # NEW: notify the session recorder + voice alerter -------------
            self.apnea_event_occurred.emit({
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "rmssd_at_event": round(float(current_rmssd), 1),
                "baseline_rmssd": round(float(normal_rmssd), 1),
                "drop_ratio": round(float(drop_ratio), 3),
                "event_count": self.apnea_event_count,
            })
            # ---------------------------------------------------------------
            self.consecutive_apnea_windows = 0
            self.apnea_cooldown = 15
        else:
            self.apnea_warning_triggered.emit(False, f"Normal HRV: {int(current_rmssd)} ms")

    def _calculate_rmssd(self, rr_list):
        if len(rr_list) < 2:
            return 0.0
        diff_rr = np.diff(rr_list)
        return float(np.sqrt(np.mean(diff_rr ** 2)))

    def _calculate_sdrr(self, rr_list):
        if len(rr_list) < 2:
            return 0.0
        return float(np.std(rr_list))

    def _handle_leads_off(self, is_off: bool):
        if is_off:
            self.sensor_status_changed.emit(False, "Electrode Disconnected!")
            self.peak_detector.last_peak_absolute_time = 0
            self.peak_detector.last_valid_rr = None
            self.peak_detector.recent_rr.clear()
            self.is_first_chunk = True
            self._live_buffer = []
            self.rr_history.clear()
            self.baseline_rmssd.clear()
            self.ai_history.clear()
            self.consecutive_apnea_windows = 0
            self.apnea_cooldown = 0
        else:
            self.sensor_status_changed.emit(True, "Sensor Connected Normally")

    def _handle_connection_error(self, error_msg: str):
        self.sensor_status_changed.emit(False, f"Error: {error_msg}")