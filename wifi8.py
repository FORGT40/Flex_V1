import sys, time, threading, queue, re, socket, logging, os, json
from datetime import datetime
from typing import Dict, Tuple, List
import numpy as np
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QGroupBox, QPushButton,
    QFileDialog, QMessageBox, QDoubleSpinBox, QProgressBar
)
from PyQt6.QtCore import QTimer, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
import pyqtgraph as pg

# configure basic logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(threadName)s %(message)s'
)

# ================= CONFIG =================
HOST = "192.168.4.1"
PORT = 5000
NUM_SENSORES = 14
ADC_RES = 4095.0
UPDATE_INTERVAL_MS = 50
MAX_HISTORY = 100000
CALIB_TIME = 5000

SENSOR_CONFIG = [
    ("Base TI (S1)", 0, 0), ("Base TI (S2)", 0, 1),
    ("Base DI (S3)", 1, 0), ("Base DI (S4)", 1, 1),
    ("Base TD (S5)", 0, 2), ("Base TD (S6)", 0, 3),
    ("Base DD (S7)", 1, 2), ("Base DD (S8)", 1, 3),
    ("Lumbar Der (S9)", 2, 0), ("Lumbar Izq (S10)", 2, 1),
    ("Hombro Der (S11)", 2, 2), ("Hombro Izq (S12)", 2, 3),
    ("Cinturon Der(S13)", 4, 1), ("Cinturon Izq (S14)", 4, 2),
]

# ================= UTIL =================
def safe_colormap():
    try:
        return pg.colormap.get("turbo")
    except:
        return None

def parse_frame_line(line: str):
    """Convierte la linea de texto en datos.
    Ahora lee 5 tokens por sensor (S_ID, Raw_Filt, Kohm_Filt, Porcentaje, Peso_Kg)
    """
    tokens = [t.strip() for t in line.split(",")]
    if len(tokens) < 5 * NUM_SENSORES:
        return None
    data = {}
    try:
        for i in range(0, 5 * NUM_SENSORES, 5):
            sid_tok, raw_tok, kohm_tok, perc_tok, peso_tok = tokens[i:i+5]
            m = re.search(r"(\d+)", sid_tok)
            if not m:
                raise ValueError(f"no sensor id in {sid_tok}")
            sid = int(m.group(1))
            data[sid] = (int(raw_tok), float(kohm_tok), float(perc_tok), float(peso_tok))
    except Exception as e:
        return None
    if len(data) != NUM_SENSORES:
        return None
    return data

# ================= WIFI THREAD =================
class WiFiReaderThread(threading.Thread):
    def __init__(self, host, port, out_queue, stop_event):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.out_queue = out_queue
        self.stop_event = stop_event

    def run(self):
        logging.info("WiFiReaderThread starting")
        while not self.stop_event.is_set():
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.connect((self.host, self.port))
                s.settimeout(0.5)
                buffer=""
                while not self.stop_event.is_set():
                    data=s.recv(2048)
                    if not data:
                        break
                    buffer+=data.decode(errors="ignore")
                    while "\n" in buffer:
                        line,buffer=buffer.split("\n",1)
                        try:
                            self.out_queue.put_nowait(line.strip())
                        except queue.Full:
                            try:
                                self.out_queue.get_nowait()
                                self.out_queue.put_nowait(line.strip())
                            except queue.Empty:
                                pass
            except Exception as e:
                time.sleep(2)
        logging.info("WiFiReaderThread exiting")

# ================= EXPORT THREAD =================
class ExportThread(QThread):
    finished = pyqtSignal(str)
    error = pyqtSignal(str)
    
    def __init__(self, record_rows, ls_calib, history_windows, default_name):
        super().__init__()
        self.record_rows = record_rows
        self.ls_calib = ls_calib
        self.history_windows = history_windows
        self.default_name = default_name
    
    def run(self):
        try:
            from openpyxl import Workbook
            wb = Workbook()
            ws = wb.active
            ws.title = "Datos"
            header = ["timestamp", "ms", "peso_real_ingresado"]
            for i in range(1, NUM_SENSORES + 1):
                header += [f"S{i}_raw", f"S{i}_kOhm", f"S{i}_perc", f"S{i}_peso_est"]
            ws.append(header)
            
            for r in self.record_rows:
                ws.append(r)
            
            if self.ls_calib:
                ws_calib = wb.create_sheet("Calibración_LS")
                ws_calib.append(["Sensor", "Coef_c0", "Coef_c1", "Coef_c2", "R²", "Puntos", "Timestamp"])
                for sid in sorted([int(k) for k in self.ls_calib.keys()]):
                    calib = self.ls_calib[str(sid)]
                    coeffs = calib['coeffs']
                    ws_calib.append([f"S{sid}", coeffs[0], coeffs[1], coeffs[2], calib['r_squared'], calib['n_points'], calib.get('timestamp', 'N/A')])
            
            wb.save(self.default_name)
            
            folder = os.path.dirname(self.default_name)
            try:
                import pyqtgraph.exporters as exporters
                for sid, hw in self.history_windows.items():
                    try:
                        fname = os.path.join(folder, f"SMF_S{sid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
                        exporter = exporters.ImageExporter(hw.plot.plotItem)
                        exporter.parameters()['width'] = 800
                        exporter.parameters()['height'] = 600
                        original_symbol = hw.curve.opts['symbol']
                        hw.curve.setSymbol(None)
                        exporter.export(fname)
                        hw.curve.setSymbol(original_symbol)
                    except Exception as e:
                        pass
            except Exception as e:
                pass
            
            self.finished.emit(f"Guardado en: {self.default_name}")
        except Exception as e:
            self.error.emit(str(e))

# ================= HISTORICAL =================
class HistoryWindow(QMainWindow):
    def __init__(self, sensor_id, global_t0, dashboard=None):
        super().__init__()
        self.sensor_id = sensor_id
        self.dashboard = dashboard
        self.setWindowTitle(f"Análisis Avanzado - S{sensor_id}")
        self.global_t0 = global_t0

        self.time_data = []
        self.res_data = []
        self.raw_data = []
        self.peso_data = []
        self.peso_estimated_data = []

        self.selected_points = []
        
        # --- SOLUCIÓN: Timer exclusivo para renderizado gráfico (10 FPS) ---
        self.render_timer = QTimer()
        self.render_timer.timeout.connect(self.render_plot)
        self.render_timer.start(100)
        self.needs_render = False

        self.plot = pg.PlotWidget()
        self.plot.setBackground("k")
        self.plot.setLabel("left", "Resistencia", units="kΩ")
        self.plot.setLabel("right", "Peso Estimado", units="kg")
        self.plot.setLabel("bottom", "Tiempo", units="s")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.setMouseEnabled(x=True, y=True)

        self.curve = self.plot.plot(pen=pg.mkPen("cyan", width=2), symbol='o', symbolSize=3, symbolBrush='cyan', name="Resistencia (kΩ)")
        self.curve_estimated = self.plot.plot(pen=pg.mkPen("orange", width=2), symbol='s', symbolSize=3, symbolBrush='orange', name="Peso Est (kg)")
        
        self.curve_estimated.setProperty('yAxisIdx', 1)
        self.plot.getAxis('right').linkToView(self.plot.getPlotItem().getViewBox())

        self.curve.sigPointsClicked.connect(self.point_clicked)

        self.text_item = pg.TextItem(color="yellow")
        self.plot.addItem(self.text_item)
        self.vLine = pg.InfiniteLine(angle=90, pen=pg.mkPen("red", width=2))
        self.plot.addItem(self.vLine)
        self.plot.addLegend(offset=(50, 50))

        central_widget = QWidget()
        layout = QVBoxLayout()
        layout.addWidget(self.plot)
        
        btn_layout = QHBoxLayout()
        export_btn = QPushButton("Exportar Segmento")
        export_btn.clicked.connect(self.export_segment)
        btn_layout.addWidget(export_btn)
        
        calib_ls_btn = QPushButton("Calibrar LS (selecciona 2 puntos)")
        calib_ls_btn.clicked.connect(self.calibrate_least_squares)
        btn_layout.addWidget(calib_ls_btn)
        
        layout.addLayout(btn_layout)
        central_widget.setLayout(layout)
        self.setCentralWidget(central_widget)

    def reset_data(self):
        self.time_data.clear()
        self.res_data.clear()
        self.raw_data.clear()
        self.peso_data.clear()
        self.peso_estimated_data.clear()
        self.selected_points.clear()
        self.curve.setData([], [])
        self.curve_estimated.setData([], [])
        self.text_item.setText("")
        self.vLine.setPos(0)
        import gc; gc.collect()

    def update_plot(self, resistencia, raw, peso_real, peso_est):
        t = time.time() - self.global_t0

        self.time_data.append(t)
        self.res_data.append(resistencia)
        self.raw_data.append(raw)
        self.peso_data.append(peso_real)
        self.peso_estimated_data.append(peso_est)

        if len(self.time_data) > MAX_HISTORY:
            self.time_data.pop(0)
            self.res_data.pop(0)
            self.raw_data.pop(0)
            self.peso_data.pop(0)
            self.peso_estimated_data.pop(0)

        # Activamos la bandera, no dibujamos aquí para salvar la CPU
        self.needs_render = True

    def render_plot(self):
        if self.needs_render:
            self.curve.setData(self.time_data, self.res_data)
            self.curve_estimated.setData(self.time_data, self.peso_estimated_data)
            self.needs_render = False

    def point_clicked(self, plot, points):
        point = points[0]
        index = point.index()

        t = self.time_data[index]
        res = self.res_data[index]
        raw = self.raw_data[index]
        peso = self.peso_data[index]
        peso_est = self.peso_estimated_data[index]

        self.vLine.setPos(t)

        if index not in self.selected_points:
            self.selected_points.append(index)

        if len(self.selected_points) > 2:
            self.selected_points.pop(0)
        
        info = (f"Tiempo: {t:.2f} s\nResistencia: {res:.2f} kΩ\nRAW: {raw}\n"
                f"Peso Real: {peso:.2f} kg\nPeso Est: {peso_est:.2f} kg")

        if len(self.selected_points) == 2:
            i1, i2 = self.selected_points
            dR = self.res_data[i2] - self.res_data[i1]
            dP = self.peso_estimated_data[i2] - self.peso_estimated_data[i1]
            info += f"\nΔResistencia: {dR:.3f} kΩ\nΔPeso Est: {dP:.3f} kg"

        self.text_item.setText(info)
        self.text_item.setPos(t, res)

    def export_segment(self):
        if len(self.selected_points) < 2: return
        i1, i2 = sorted(self.selected_points)
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["Tiempo (s)", "Resistencia (kΩ)", "RAW", "Peso (kg)", "Peso Est. LS (kg)"])
        for i in range(i1, i2 + 1):
            ws.append([self.time_data[i], self.res_data[i], self.raw_data[i], self.peso_data[i], self.peso_estimated_data[i]])
        wb.save(f"Segmento_S{self.sensor_id}.xlsx")

    def calibrate_least_squares(self):
        if len(self.selected_points) < 2:
            QMessageBox.warning(self, "Error", "Selecciona al menos 2 puntos")
            return
        
        i1, i2 = sorted(self.selected_points)
        raw_vals = [self.raw_data[i] for i in range(i1, i2 + 1)]
        peso_vals = [self.peso_data[i] for i in range(i1, i2 + 1)]
        
        if len(set(peso_vals)) < 2:
            QMessageBox.warning(self, "Error", "El peso debe variar en el rango seleccionado")
            return
        
        try:
            coeffs = np.polyfit(raw_vals, peso_vals, deg=2)
            self.ask_save_calibration(coeffs, raw_vals, peso_vals)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Fallo en ajuste LS: {e}")
    
    def ask_save_calibration(self, coeffs, raw_vals, peso_vals):
        y_pred = np.polyval(coeffs, raw_vals)
        ss_res = np.sum((np.array(peso_vals) - y_pred) ** 2)
        ss_tot = np.sum((np.array(peso_vals) - np.mean(peso_vals)) ** 2)
        r_squared = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0
        
        msg = (f"Calibración LS S{self.sensor_id}:\nPolinomio: {coeffs[0]:.6f}*r² + {coeffs[1]:.6f}*r + {coeffs[2]:.6f}\nR² = {r_squared:.4f}\n¿Guardar y enviar a ESP32?")
        
        reply = QMessageBox.question(self, "Guardar LS", msg)
        if reply == QMessageBox.StandardButton.Yes:
            if self.dashboard:
                self.dashboard.add_ls_calibration(self.sensor_id, coeffs.tolist(), float(r_squared), len(raw_vals))
                self.dashboard.send_ls_calibration_to_esp(self.sensor_id, coeffs) # ENVÍO A LA ESP32
                QMessageBox.information(self, "Guardado", f"Calibración LS enviada a la ESP32 para S{self.sensor_id}")

# ================= HEATMAP =================
class SensorHeatmapWidget(pg.GraphicsLayoutWidget):
    def __init__(self,name):
        super().__init__()
        self.vb=self.addViewBox()
        self.vb.setAspectLocked(True)
        self.img=pg.ImageItem()
        self.vb.addItem(self.img)

        cmap=safe_colormap()
        if cmap: self.img.setLookupTable(cmap.getLookupTable())

        self.img.setLevels([0,150])
        self.vb.setRange(xRange=(0,5),yRange=(0,5))

        self.base_name=name
        self.label=QLabel(f"{name} (0%)")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("font-weight:bold;color:#dddddd;")

        self.base=np.array([
            [0.2,0.3,0.4,0.3,0.2],
            [0.3,0.6,0.8,0.6,0.3],
            [0.4,0.8,1.0,0.8,0.4],
            [0.3,0.6,0.8,0.6,0.3],
            [0.2,0.3,0.4,0.3,0.2]
        ],dtype=np.float32)

    def update_heatmap(self, p_real):
        p = max(0, p_real)
        self.img.setLevels([0, 150])

        if p <= 55: scale = p
        elif p <= 65: scale = 55 + (p - 55) * 1.2
        elif p <= 75: scale = 67 + (p - 65) * 1.5
        elif p <= 85: scale = 82 + (p - 75) * 1.7
        elif p <= 95: scale = 100 + (p - 85) * 2
        else: scale = min(150, 120 + (p - 95) * 3)

        self.img.setImage(self.base * scale, autoLevels=False)
        self.label.setText(f"{self.base_name} ({p_real:.1f}%)")

# ================= DASHBOARD =================
class SeatDashboard(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SMF - Edge Computing Profesional")
        self.setMinimumSize(1500,850)

        self.queue=queue.Queue(maxsize=1000)
        self.stop_event=threading.Event()
        self.thread=None

        self.history_windows={}
        self.record_rows=[]
        self.is_recording=False
        self.t0=time.time()
        self.global_t0 = None

        self.calibrated=False
        self.calib_min={i:4095 for i in range(1,NUM_SENSORES+1)}
        self.calib_max={i:0 for i in range(1,NUM_SENSORES+1)}
        self.calib_phase=0
        self.calib_paused=False
        self.calib_version = 0
        self.calib_timestamp = "Nunca"
        self.calib_start_time=0
        self.prev_calib_min = None
        self.prev_calib_max = None
        
        self.ls_calib = {}
        self.load_ls_calibration()

        main=QWidget()
        layout=QHBoxLayout()
        main.setLayout(layout)
        self.setCentralWidget(main)

        left=QGroupBox("Mapa de Calor")
        grid=QGridLayout()
        self.heatmaps={}
        for name,row,col in SENSOR_CONFIG:
            sid=int(re.search(r"S(\d+)",name).group(1))
            hw=SensorHeatmapWidget(name)
            self.heatmaps[sid]=hw
            cont=QVBoxLayout()
            cont.addWidget(hw.label)
            cont.addWidget(hw)
            btn=QPushButton("Histórico")
            btn.clicked.connect(lambda _,s=sid:self.open_history(s))
            cont.addWidget(btn)
            w=QWidget(); w.setLayout(cont)
            grid.addWidget(w,row,col)
        left.setLayout(grid)
        layout.addWidget(left,3)

        right=QGroupBox("Datos")
        v=QVBoxLayout()

        self.connect_btn=QPushButton("Conectar WiFi")
        self.connect_btn.clicked.connect(self.toggle_connection)
        v.addWidget(self.connect_btn)

        self.calib_btn=QPushButton("Calibrar Máx/Mín")
        self.calib_btn.clicked.connect(self.start_calibration)
        v.addWidget(self.calib_btn)

        self.calib_continue_btn=QPushButton("Continuar Calibración")
        self.calib_continue_btn.clicked.connect(self.continue_calibration)
        self.calib_continue_btn.setVisible(False)
        self.calib_continue_btn.setStyleSheet("background-color: #f39c12; color: white;")
        v.addWidget(self.calib_continue_btn)

        self.calib_status=QLabel("Sin calibrar")
        v.addWidget(self.calib_status)

        self.calib_progress = QProgressBar()
        self.calib_progress.setRange(0, 100)
        self.calib_progress.setValue(0)
        self.calib_progress.setVisible(False)
        v.addWidget(self.calib_progress)

        self.record_btn=QPushButton("Iniciar Grabación")
        self.record_btn.clicked.connect(self.toggle_recording)
        v.addWidget(self.record_btn)

        self.weight_spin=QDoubleSpinBox()
        self.weight_spin.setSuffix(" kg")
        self.weight_spin.setRange(0,300)
        v.addWidget(self.weight_spin)

        header=QHBoxLayout()
        for h in ["Sensor","RAW Filt","Resistencia","Peso (kg)"]:
            lbl=QLabel(h); lbl.setFont(QFont("Arial",10,QFont.Weight.Bold))
            header.addWidget(lbl)
        v.addLayout(header)

        self.table_labels={}
        for i in range(1,NUM_SENSORES+1):
            row=QHBoxLayout()
            lbl_id=QLabel(f"S{i}")
            lbl_raw=QLabel("0")
            lbl_res=QLabel("0.00 kΩ")
            lbl_peso=QLabel("0.00 kg")
            row.addWidget(lbl_id)
            row.addWidget(lbl_raw)
            row.addWidget(lbl_res)
            row.addWidget(lbl_peso)
            self.table_labels[i]=(lbl_raw,lbl_res,lbl_peso)
            v.addLayout(row)

        self.status=QLabel("No conectado")
        v.addWidget(self.status)

        right.setLayout(v)
        layout.addWidget(right,2)

        self.timer=QTimer()
        self.timer.timeout.connect(self.poll)
        self.timer.start(UPDATE_INTERVAL_MS)

        self.wifi_status_timer = QTimer()
        self.wifi_status_timer.timeout.connect(self.update_wifi_label)
        self.wifi_status_timer.start(3000)

    def load_ls_calibration(self):
        calib_file = "calib_ls.json"
        if os.path.exists(calib_file):
            try:
                with open(calib_file, 'r') as f:
                    self.ls_calib = json.load(f)
            except Exception:
                self.ls_calib = {}
        else:
            self.ls_calib = {}

    def save_ls_calibration(self):
        try:
            with open("calib_ls.json", 'w') as f:
                json.dump(self.ls_calib, f, indent=2)
        except Exception:
            pass

    def add_ls_calibration(self, sensor_id, coeffs, r_squared, n_points):
        self.ls_calib[str(sensor_id)] = {
            'coeffs': coeffs, 'r_squared': r_squared,
            'n_points': n_points, 'timestamp': datetime.now().isoformat()
        }
        self.save_ls_calibration()
        
    def send_ls_calibration_to_esp(self, sensor_id, coeffs):
        """ Envía la formula ajustada por Python directo a la ESP32 """
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect((HOST, PORT))
            cmd = f"SET_LS_CALIB,{sensor_id},{coeffs[0]:.6f},{coeffs[1]:.6f},{coeffs[2]:.6f}\n"
            s.sendall(cmd.encode())
            s.close()
        except Exception as e:
            logging.warning(f"Error enviando LS a ESP32: {e}")

    def update_wifi_label(self):
        """Solución Anti-Freeze: Evita checar procesos pesados de red de Windows"""
        is_running = self.thread is not None and self.thread.is_alive()
        if is_running:
            if self.calibrated: self.status.setText(f"Conectado a la Silla - Recibiendo")
            else: self.status.setText(f"Conectado a la Silla - Esperando calibración...")
        else:
            self.status.setText(f"Desconectado")

    # ================= CALIBRACION =================
    def start_calibration(self):
        if self.calib_phase != 0 or self.calib_paused:
            self.calib_phase = 0
            self.calib_paused = False
            self.calib_progress.setVisible(False)
            self.calib_progress.setValue(0)
            self.calib_btn.setText("Calibrar")
            self.calib_btn.setStyleSheet("")
            self.calib_continue_btn.setVisible(False)
            if self.prev_calib_min and self.prev_calib_max:
                self.calibrated = True
                self.calib_status.setText(f"Calibración v{self.calib_version} | {self.calib_timestamp}")
            else:
                self.calibrated = False
                self.calib_status.setText("Sin calibrar")
            return

        if self.calibrated:
            self.prev_calib_min = self.calib_min.copy()
            self.prev_calib_max = self.calib_max.copy()

        self.calibrated = False
        self.calib_min = {i:4095 for i in range(1,NUM_SENSORES+1)}
        self.calib_max = {i:0 for i in range(1,NUM_SENSORES+1)}

        self.calib_phase = 1
        self.calib_paused = False
        self.calib_start_time = time.time()

        self.calib_status.setText("Fase 1: Sin carga...")
        self.calib_btn.setText("Cancelar Calibración")
        self.calib_btn.setStyleSheet("background-color: red; color: white;")
        self.calib_continue_btn.setVisible(False)

        self.calib_progress.setVisible(True)
        self.calib_progress.setValue(0)

    def continue_calibration(self):
        if self.calib_paused:
            self.calib_paused = False
            self.calib_phase = 2
            self.calib_start_time = time.time()
            self.calib_status.setText("Fase 2: Carga máxima...")
            self.calib_continue_btn.setVisible(False)
            self.calib_progress.setValue(0)

    def handle_calibration(self, frame):
        if self.calib_paused: return
        elapsed = (time.time() - self.calib_start_time) * 1000
        progress = min(int((elapsed / CALIB_TIME) * 100), 100)

        if self.calib_phase == 1:
            self.calib_progress.setValue(progress)
            for i in range(1, NUM_SENSORES+1):
                raw = frame[i][0]
                self.calib_min[i] = min(self.calib_min[i], raw)
            if elapsed > CALIB_TIME:
                self.calib_paused = True
                self.calib_status.setText("Fase 1 completada. Aplica peso máximo y presiona 'Continuar'")
                self.calib_continue_btn.setVisible(True)

        elif self.calib_phase == 2:
            self.calib_progress.setValue(progress)
            for i in range(1, NUM_SENSORES+1):
                raw = frame[i][0]
                self.calib_max[i] = max(self.calib_max[i], raw)
            if elapsed > CALIB_TIME:
                self.calib_phase = 0
                self.calib_paused = False
                self.calibrated = True
                self.calib_progress.setVisible(False)
                self.calib_progress.setValue(0)
                self.calib_btn.setText("Calibrar")
                self.calib_btn.setStyleSheet("")
                self.calib_continue_btn.setVisible(False)
                self.calib_status.setText("Calibración completada - enviando a ESP32...")
                self.send_calibration_to_esp()

    # ================= EXCEL =================
    def toggle_recording(self):
        if not self.is_recording:
            import gc; gc.collect()
            if self.global_t0 is None: self.global_t0 = time.time()
            for hw in list(self.history_windows.values()): hw.reset_data()
            for i in range(1, NUM_SENSORES+1):
                if i not in self.history_windows: self.open_history(i)

            self.record_rows=[]
            self.t0=time.time()
            self.is_recording=True
            self.record_btn.setText("Detener y Guardar")
        else:
            self.is_recording=False
            self.record_btn.setText("Iniciar Grabación")
            self.save_excel()

    def save_excel(self):
        name = f"SMF_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "Guardar Excel", name, "Excel (*.xlsx)")
        if path:
            from PyQt6.QtWidgets import QProgressDialog
            progress = QProgressDialog("Guardando datos...", "Cancelar", 0, 0, self)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.show()
            
            self.export_thread = ExportThread(self.record_rows.copy(), self.ls_calib.copy(), self.history_windows.copy(), path)
            self.export_thread.finished.connect(lambda msg: self.on_export_finished(msg, progress))
            self.export_thread.error.connect(lambda err: self.on_export_error(err, progress))
            self.export_thread.start()
    
    def on_export_finished(self, message, progress):
        progress.close()
        QMessageBox.information(self, "Guardado", message)
    
    def on_export_error(self, error_msg, progress):
        progress.close()
        QMessageBox.critical(self, "Error al guardar", f"Fallo en la exportación:\n{error_msg}")

    def toggle_connection(self):
        if self.thread and self.thread.is_alive():
            self.stop_event.set()
            self.thread.join(timeout=2)
            self.thread = None
            self.connect_btn.setText("Conectar WiFi")
            self.connect_btn.setStyleSheet("")
        else:
            self.stop_event.clear()
            self.thread = WiFiReaderThread(HOST, PORT, self.queue, self.stop_event)
            self.thread.start()
            self.connect_btn.setText("Desconectar WiFi")
            self.connect_btn.setStyleSheet("background-color: #2ecc71; color: black;")
        self.update_wifi_label()

    def open_history(self,sid):
        if sid not in self.history_windows:
            hw = HistoryWindow(sid, self.global_t0, dashboard=self)
            hw.destroyed.connect(lambda _,s=sid: self.history_windows.pop(s, None))
            self.history_windows[sid]=hw
        self.history_windows[sid].show()

    def poll(self):
        """Solución Anti-Freeze: Limitamos a 50 tramas por tick del reloj"""
        try:
            procesados = 0
            while procesados < 50:
                line=self.queue.get_nowait()
                if line.startswith("CALIB"):
                    tokens=line.split(",")
                    self.calib_version = int(tokens[1])
                    self.calib_timestamp = tokens[2]
                    values = tokens[3:]
                    idx=0
                    for i in range(1,NUM_SENSORES+1):
                        self.calib_min[i] = int(values[idx])
                        self.calib_max[i] = int(values[idx+1])
                        idx += 2
                    self.calibrated=True
                    self.calib_status.setText(f"Calibración v{self.calib_version} | {self.calib_timestamp}")
                    continue

                frame=parse_frame_line(line)
                if frame:
                    if self.calib_phase!=0: self.handle_calibration(frame)
                    self.process(frame)
                procesados += 1
        except queue.Empty:
            pass

    def process(self, frame):
        """Procesa datos puros enviados por la ESP32 (El Edge Computing hace el resto)"""
        if self.global_t0 is None: self.global_t0 = time.time()

        if self.is_recording:
            ts=datetime.now().isoformat()
            ms=int((time.time()-self.t0)*1000)
            peso=self.weight_spin.value()
            row=[ts,ms,peso]
            for i in range(1,NUM_SENSORES+1):
                raw, kohm, perc, peso_est = frame[i]
                row += [raw, kohm, perc, peso_est]
            self.record_rows.append(row)
            if len(self.record_rows) > MAX_HISTORY: self.record_rows.pop(0)

        for i in range(1,NUM_SENSORES+1):
            raw, kohm, perc, peso_est = frame[i]
            
            self.heatmaps[i].update_heatmap(perc)
            
            self.table_labels[i][0].setText(str(raw))
            self.table_labels[i][1].setText(f"{kohm:.2f} kΩ")
            self.table_labels[i][2].setText(f"{peso_est:.2f} kg")
            
            if i in self.history_windows:
                peso_real = self.weight_spin.value()
                self.history_windows[i].update_plot(kohm, raw, peso_real, peso_est)

    def closeEvent(self,event):
        if self.is_recording:
            reply=QMessageBox.question(self,"Salir","Hay grabación activa. ¿Guardar antes de salir?",QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No|QMessageBox.StandardButton.Cancel)
            if reply==QMessageBox.StandardButton.Yes: self.save_excel()
            elif reply==QMessageBox.StandardButton.Cancel: event.ignore(); return
        if self.thread and self.thread.is_alive():
            self.stop_event.set()
            self.thread.join(timeout=2)
        event.accept()

    def send_calibration_to_esp(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect((HOST, PORT))
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cmd = "SET_CALIB," + timestamp
            for i in range(1, NUM_SENSORES+1):
                cmd += f",{self.calib_min[i]},{self.calib_max[i]}"
            s.sendall((cmd + "\n").encode())
            s.close()
        except Exception as e:
            print("Error enviando calibración:", e)

if __name__=="__main__":
    app=QApplication(sys.argv)
    window=SeatDashboard()
    window.show()
    sys.exit(app.exec())