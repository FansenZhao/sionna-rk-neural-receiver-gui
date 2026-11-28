#!/usr/bin/env python3
"""Read-only NRX dashboard. Python standard library only; no gNB changes."""
import argparse
import copy
import csv
import io
import json
import math
import re
import shlex
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+|nan|inf)"
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
FRESH_SECONDS = 10
UE_RETENTION_SECONDS = 24 * 3600
MAX_RECENT_UES = 128


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def option(arguments, name):
    try:
        parts = shlex.split(arguments)
        return parts[parts.index(name) + 1]
    except (ValueError, IndexError):
        return None


def read_config(root, env_path):
    """Read only the needed settings. Never execute/source a user's .env."""
    result = {"env_path": str(env_path), "extra_options": "", "error": None}
    try:
        values = {}
        for line in env_path.read_text().splitlines():
            match = re.match(r'^\s*(GNB_EXTRA_OPTIONS|GNB_CONFIG)\s*=\s*(.*?)\s*$', line)
            if match:
                values[match[1]] = match[2].strip('"\'')
        result["extra_options"] = values.get("GNB_EXTRA_OPTIONS", "")
        result["receiver"] = option(result["extra_options"], "--loader.receiver.shlibversion")
        result["ul_max_mcs"] = number(option(result["extra_options"], "--MACRLCs.[0].ul_max_mcs"))
        conf = (env_path.parent / values.get("GNB_CONFIG", "../common/gnb.sa.band78.24prbs.conf")).resolve()
        result["gnb_config_path"] = str(conf)
        content = re.sub(r"(?m)#.*$|//[^\n]*", "", conf.read_text())
        for key in ("ul_carrierBandwidth", "ul_subcarrierSpacing", "ul_frequencyBand", "physCellId"):
            match = re.search(r"\b" + key + r"\s*=\s*(\d+)", content)
            result[key] = int(match[1]) if match else None
        mu = result.get("ul_subcarrierSpacing")
        result["scs_khz"] = 15 * 2 ** mu if mu is not None else None
        result["slot_us"] = 1000 / 2 ** mu if mu is not None else None
    except OSError as exc:
        result["error"] = str(exc)
    model = "plugins/neural_receiver/models/nrx_oai.plan"
    override = root / "plugins/neural_receiver/config/receiver_trt.config"
    if override.is_file():
        lines = override.read_text().splitlines()
        if lines and lines[0].strip():
            model = lines[0].strip()
    result["model"] = model
    # A container-absolute model path cannot be resolved against the host.
    candidate = root / model if not Path(model).is_absolute() else None
    result["model_bytes"] = candidate.stat().st_size if candidate and candidate.is_file() else None
    result["model_scope"] = "宿主机配置文件；不等同于运行中引擎元数据"
    return result


class Telemetry:
    def __init__(self):
        self.lock = threading.RLock()
        self.ues = {}
        self.nrx = {}
        self.logs = deque(maxlen=120)
        self.history = deque(maxlen=900)
        self.last_log = None
        self.runtime = {"running": False, "loaded": None, "error": "正在连接 Docker"}
        self.gpus = []
        self.gpu_error = None
        self.config = {}
        self.collector_error = None
        self.receiver_error_at = None

    def reset(self):
        with self.lock:
            self.ues.clear()
            self.nrx.clear()
            self.logs.clear()
            self.history.clear()
            self.last_log = None
            self.receiver_error_at = None

    def feed(self, raw, now=None):
        now = now if now is not None else time.time()
        line = ANSI.sub("", raw.strip())
        # Docker --timestamps provides wall time even for continuation lines.
        stamp, _, rest = line.partition(" ")
        if re.match(r"^\d{4}-\d\d-\d\dT", stamp):
            try:
                now = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                line = rest
            except ValueError:
                pass
        with self.lock:
            self.last_log = max(now, self.last_log or now)
            match = re.search(rf"({NUMBER})\s+infer / s\s*@\s*({NUMBER})\s+us / infer", line, re.I)
            if match:
                self.nrx.update(at=now, rate=number(match[1]), latency_us=number(match[2]))
            match = re.search(rf"({NUMBER})\s+PRBs / s\s*@\s*({NUMBER})\s+us / PRB", line, re.I)
            if match:
                self.nrx.update(prb_at=now, prb_rate=number(match[1]), us_per_prb=number(match[2]))
            # RRC lifecycle evidence remains visible after live MAC data stops.
            # A CU UE ID (e.g. "UE 3: Chose AMF") is not an RNTI.
            lifecycle = re.search(r"RNTI ([0-9a-fA-F]+)\).*?(Received RRCSetupComplete|Send RRC Release|Remove UE context)", line)
            if lifecycle:
                rnti = lifecycle[1].lower()
                ue = self.ues.setdefault(rnti, {"rnti": rnti})
                connected = lifecycle[2] == "Received RRCSetupComplete"
                ue.update(last_seen=now, rrc_at=now, rrc_state="connected" if connected else "released")
                if connected:
                    # A reused RNTI begins a new counter baseline.
                    for key in ("bytes_at", "rx_bytes", "tx_bytes", "ul_at", "ul_mbps", "dl_mbps"):
                        ue.pop(key, None)
            match = re.search(r"^UE (?:RNTI )?([0-9a-fA-F]{4})(?::|\s)", line)
            if match:
                rnti = match[1].lower()
                ue = self.ues.setdefault(rnti, {"rnti": rnti})
                ue["last_seen"] = now
                rsrp = re.search(r"average RSRP (-?\d+)", line)
                if rsrp:
                    ue["rsrp_dbm"] = int(rsrp[1])
                uplink = re.search(rf"ulsch_rounds ([\d/]+), ulsch_errors (\d+), ulsch_DTX (\d+), BLER ({NUMBER}) MCS \((\d+)\) (\d+) \(Qm (\d+).*?NPRB (\d+)\s+SNR ({NUMBER})", line)
                if uplink:
                    ue.update(ul_at=now, rrc_state="connected", rounds=[int(x) for x in uplink[1].split("/")],
                              errors=int(uplink[2]), dtx=int(uplink[3]), bler=number(uplink[4]),
                              mcs_table=int(uplink[5]), mcs=int(uplink[6]), qm=int(uplink[7]),
                              prbs=int(uplink[8]), snr_db=number(uplink[9]))
                counters = re.search(r"MAC:\s+TX\s+(\d+)\s+RX\s+(\d+) bytes", line)
                if counters:
                    tx, rx = int(counters[1]), int(counters[2])
                    elapsed = now - ue.get("bytes_at", now)
                    valid = 0 < elapsed <= FRESH_SECONDS and rx >= ue.get("rx_bytes", rx) and tx >= ue.get("tx_bytes", tx)
                    ue["ul_mbps"] = (rx - ue["rx_bytes"]) * 8 / elapsed / 1e6 if valid else None
                    ue["dl_mbps"] = (tx - ue["tx_bytes"]) * 8 / elapsed / 1e6 if valid else None
                    ue.update(rx_bytes=rx, tx_bytes=tx, bytes_at=now)
            if len(self.ues) > MAX_RECENT_UES:
                oldest = min(self.ues, key=lambda key: self.ues[key].get("last_seen", 0))
                del self.ues[oldest]
            if line and (lifecycle or re.search(r"NRX:|infer / s|PRBs / s|receiver|TensorRT|ulsch_rounds|error|fail|warning", line, re.I)):
                error = bool(re.search(r"unavailable|Error loading|Error starting|failed|fatal|Assertion", line, re.I))
                if error and re.search(r"receiver|TensorRT|NRX", line, re.I):
                    self.receiver_error_at = now
                self.logs.append({"at": now, "level": "error" if error else "info", "text": line[:1200]})

    def point(self, now):
        ues = []
        for ue in sorted(self.ues.values(), key=lambda u: u.get("last_seen", 0), reverse=True):
            if now - ue.get("last_seen", 0) > UE_RETENTION_SECONDS:
                continue
            item = copy.deepcopy(ue)
            item["fresh"] = ue.get("rrc_state") != "released" and now - ue.get("ul_at", 0) <= FRESH_SECONDS
            if not item["fresh"]:
                for key in ("bler", "mcs", "qm", "prbs", "snr_db", "rsrp_dbm"):
                    item[key] = None
            if not item["fresh"] or now - ue.get("bytes_at", 0) > FRESH_SECONDS:
                item["ul_mbps"] = item["dl_mbps"] = None
            ues.append(item)
        nrx = copy.deepcopy(self.nrx)
        nrx["fresh"] = now - nrx.get("at", 0) <= FRESH_SECONDS
        if not nrx["fresh"]:
            nrx["rate"] = nrx["latency_us"] = None
        if now - nrx.get("prb_at", 0) > FRESH_SECONDS:
            nrx["prb_rate"] = nrx["us_per_prb"] = None
        active = [u for u in ues if u["fresh"]]
        if not self.runtime.get("running"):
            state, reason = "offline", "基站容器未运行或暂不可访问"
        elif self.receiver_error_at and now - self.receiver_error_at < 30:
            state, reason = "error", "接收机报告错误，请查看下方日志"
        elif nrx["fresh"] and (nrx.get("rate") or 0) > 0:
            state, reason = "active", "已收到 NRX 推理统计，正在处理 16-QAM 上行"
        elif self.runtime.get("loaded") is False:
            state, reason = "disabled", "运行中进程未发现 libreceiver_trt.so 映射"
        elif active and all(u.get("qm", 0) < 4 for u in active):
            state, reason = "fallback", "当前 UL 为 QPSK：代码在 Qm < 4 时回退至传统接收机，等待 16-QAM 业务"
        elif not active:
            state, reason = "no_ue", "没有近期 UE 上行统计；请确认 UE 已接入并发起数据连接"
            if ues and ues[0].get("rrc_state") == "released":
                reason = f"最近 UE 0x{ues[0]['rnti']} 的 RRC 连接已释放；保留连接记录，实时指标置空。等待 UE 重新建立数据连接。"
        else:
            state, reason = "waiting", "等待 NRX 推理日志；已加载插件不代表当前正在执行推理"
        rates = [u["ul_mbps"] for u in active if u.get("ul_mbps") is not None]
        return {"at": now, "state": state, "reason": reason, "nrx": nrx, "ues": ues,
                "ul_mbps": sum(rates) if rates else None, "ue_count": len(active),
                "gpu_util": self.gpus[0].get("util_pct") if self.gpus else None}

    def snapshot(self, include_history=True):
        with self.lock:
            now = time.time()
            data = self.point(now)
            data.update(runtime=copy.deepcopy(self.runtime), config=copy.deepcopy(self.config),
                        gpus=copy.deepcopy(self.gpus), gpu_error=self.gpu_error,
                        last_log=self.last_log, collector_error=self.collector_error,
                        logs=list(self.logs), fresh_seconds=FRESH_SECONDS)
            if include_history:
                data["history"] = list(self.history)
            return data


def run_command(args, timeout=5):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[:400])
    return result.stdout


class Collector:
    def __init__(self, telemetry, root, env_path, container, interval):
        self.data, self.root, self.env_path = telemetry, root, env_path
        self.container, self.interval = container, interval
        self.stop = threading.Event()
        self.process = None
        self.generation = None

    def inspect(self):
        info = json.loads(run_command(["docker", "inspect", self.container]))[0]
        state = info["State"]
        generation = (info["Id"], state["StartedAt"])
        with self.data.lock:
            if self.generation is not None and generation != self.generation:
                # Stop the old stream before allowing a new boot's evidence.
                if self.process and self.process.poll() is None:
                    self.process.terminate()
                self.data.reset()
            self.generation = generation
        runtime = {"container": self.container, "running": state["Running"],
                   "started_at": state["StartedAt"], "health": state.get("Health", {}).get("Status", "unknown"),
                   "loaded": None, "checked_at": time.time(), "error": None}
        if state["Running"]:
            # Fixed read-only script; no browser-supplied command or interpolation.
            script = ('for p in /proc/[0-9]*; do '
                      'if [ "$(cat "$p/comm" 2>/dev/null)" = nr-softmodem ]; then '
                      'tr "\\000" " " < "$p/cmdline"; printf "\\n"; '
                      'grep -m1 libreceiver_trt.so "$p/maps"; fi; done; true')
            result = run_command(["docker", "exec", self.container, "sh", "-c", script])
            runtime["loaded"] = "libreceiver_trt.so" in result
            command = next((line for line in result.splitlines() if "nr-softmodem" in line), "")
            runtime["receiver"] = option(command, "--loader.receiver.shlibversion")
            runtime["ul_max_mcs"] = number(option(command, "--MACRLCs.[0].ul_max_mcs"))
            runtime["thread_pool"] = option(command, "--thread-pool")
        with self.data.lock:
            self.data.runtime = runtime

    def logs(self):
        while not self.stop.is_set():
            try:
                # Bounded backfill also reconnects after Docker/container restarts.
                self.process = subprocess.Popen(
                    ["docker", "logs", "--follow", "--timestamps", "--tail", "4000", self.container],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
                with self.data.lock:
                    self.data.collector_error = None
                for line in self.process.stdout:
                    if self.stop.is_set():
                        break
                    # Avoid replaying old counters on reconnection.
                    try:
                        stamp = datetime.fromisoformat(line.split(" ", 1)[0].replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        with self.data.lock:
                            self.data.collector_error = line.strip()[:400]
                        continue
                    with self.data.lock:
                        if self.data.last_log is None or stamp >= self.data.last_log:
                            self.data.feed(line)
                if not self.stop.is_set():
                    with self.data.lock:
                        self.data.collector_error = "日志流已断开，正在重连"
            except (OSError, ValueError) as exc:
                with self.data.lock:
                    self.data.collector_error = str(exc)
            finally:
                if self.process:
                    if self.process.poll() is None:
                        self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                    if self.process.stdout:
                        self.process.stdout.close()
            self.stop.wait(3)

    def poll(self):
        tick = 0
        while not self.stop.is_set():
            if tick % 5 == 0:
                try:
                    self.inspect()
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    with self.data.lock:
                        self.data.runtime = {"container": self.container, "running": False,
                                             "loaded": None, "error": str(exc), "checked_at": time.time()}
                try:
                    config = read_config(self.root, self.env_path)
                    with self.data.lock:
                        self.data.config = config
                except OSError as exc:
                    with self.data.lock:
                        self.data.config = {"error": str(exc)}
            try:
                output = run_command(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw", "--format=csv,noheader,nounits"], timeout=3)
                gpus = []
                for row in csv.reader(io.StringIO(output)):
                    if len(row) == 6:
                        gpu = dict(zip(("util_pct", "memory_used_mb", "memory_total_mb", "temp_c", "power_w"), map(number, row[1:])))
                        gpu.update(name=row[0].strip(), at=time.time())
                        gpus.append(gpu)
                with self.data.lock:
                    self.data.gpus, self.data.gpu_error = gpus, None
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                with self.data.lock:
                    self.data.gpus, self.data.gpu_error = [], str(exc)
            with self.data.lock:
                now = time.time()
                self.data.ues = {k: v for k, v in self.data.ues.items() if now - v.get("last_seen", 0) < UE_RETENTION_SECONDS}
                self.data.history.append(self.data.point(now))
            tick += 1
            self.stop.wait(self.interval)


def make_handler(data):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path in ("/api/state", "/api/export"):
                body = json.dumps(data.snapshot(), ensure_ascii=False, allow_nan=False).encode()
                content_type = "application/json; charset=utf-8"
            elif path == "/api/health":
                body, content_type = b'{"ok":true}', "application/json"
            elif path in ("/", "/app.js", "/style.css"):
                filename = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}[path]
                body = (HERE / "static" / filename).read_bytes()
                content_type = {"/": "text/html; charset=utf-8", "/app.js": "text/javascript; charset=utf-8", "/style.css": "text/css; charset=utf-8"}[path]
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
            if path == "/api/export":
                self.send_header("Content-Disposition", 'attachment; filename="nrx-telemetry.json"')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--container", default="oai-gnb")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--env", type=Path, help="Defaults to ROOT/config/b200/.env")
    parser.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 1:
        parser.error("--interval must be at least 1 second")
    data = Telemetry()
    collector = Collector(data, args.root, args.env or args.root / "config/b200/.env", args.container, args.interval)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(data))
    def stop(*_):
        collector.stop.set()
        if collector.process and collector.process.poll() is None:
            collector.process.terminate()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    threads = [threading.Thread(target=target, daemon=True) for target in (collector.poll, collector.logs)]
    for thread in threads:
        thread.start()
    print(f"NRX dashboard: http://{args.host}:{args.port} (read-only, container={args.container})", flush=True)
    try:
        server.serve_forever()
    finally:
        collector.stop.set()
        server.server_close()
        for thread in threads:
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
