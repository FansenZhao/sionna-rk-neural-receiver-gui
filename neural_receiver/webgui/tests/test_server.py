import importlib.util
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

spec = importlib.util.spec_from_file_location("nrx_server", Path(__file__).resolve().parents[1] / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

UL = "UE ada2: ulsch_rounds 25230/1/0/0, ulsch_errors 0, ulsch_DTX 1, BLER 0.02000 MCS (1) 0 (Qm 2 deltaMCS 0 dB) NPRB 5  SNR 21.0 dB CCE fail 0"


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.data = server.Telemetry()
        self.data.runtime = {"running": True, "loaded": True}

    def test_actual_oai_uplink_and_qpsk_fallback(self):
        self.data.feed(UL, 100)
        point = self.data.point(101)
        self.assertEqual(point["state"], "fallback")
        ue = point["ues"][0]
        self.assertEqual((ue["rnti"], ue["mcs"], ue["qm"], ue["prbs"]), ("ada2", 0, 2, 5))
        self.assertEqual(ue["rounds"], [25230, 1, 0, 0])
        self.assertEqual(ue["bler"], .02)
        self.assertEqual(ue["snr_db"], 21)
        self.assertIsNone(point["nrx"]["latency_us"])

    def test_docker_timestamp_and_nrx_units(self):
        self.data.feed("2026-11-27T14:30:00.123456789Z     120.00 infer / s @ 180.25 us / infer")
        self.data.feed("2026-11-27T14:30:00.123456790Z    2880.00 PRBs / s @ 7.51 us / PRB")
        point = self.data.point(self.data.last_log + 1)
        self.assertEqual(point["state"], "active")
        self.assertEqual(point["nrx"]["latency_us"], 180.25)
        self.assertEqual(point["nrx"]["prb_rate"], 2880)
        self.assertAlmostEqual(self.data.last_log % 1, .123456, places=5)

    def test_nan_and_inf_never_leak_into_json(self):
        self.data.feed("0.00 infer / s @ -nan us / infer", time.time())
        self.data.feed("0.00 PRBs / s @ inf us / PRB", time.time())
        payload = self.data.snapshot()
        self.assertIsNone(payload["nrx"]["latency_us"])
        json.dumps(payload, allow_nan=False)

    def test_throughput_direction_counter_reset_and_gap(self):
        self.data.feed(UL, 100)
        self.data.feed("UE ada2: MAC: TX 100 RX 100 bytes", 100)
        self.assertIsNone(self.data.ues["ada2"]["ul_mbps"])
        self.data.feed("UE ada2: MAC: TX 125100 RX 250100 bytes", 102)
        self.assertEqual(self.data.ues["ada2"]["ul_mbps"], 1)
        self.assertEqual(self.data.ues["ada2"]["dl_mbps"], .5)
        self.data.feed("UE ada2: MAC: TX 10 RX 10 bytes", 104)
        self.assertIsNone(self.data.ues["ada2"]["ul_mbps"])
        self.data.feed("UE ada2: MAC: TX 100 RX 100 bytes", 200)
        self.assertIsNone(self.data.ues["ada2"]["ul_mbps"])

    def test_stale_values_are_not_live_metrics(self):
        self.data.feed(UL, 100)
        self.data.feed("120.00 infer / s @ 180.25 us / infer", 100)
        point = self.data.point(120)
        self.assertEqual(point["ue_count"], 0)
        self.assertIsNone(point["nrx"]["latency_us"])
        self.assertIsNone(point["ues"][0]["mcs"])
        self.assertNotEqual(point["state"], "active")

    def test_multi_ue_and_restart(self):
        self.data.feed(UL, 100)
        self.data.feed(UL.replace("ada2", "bb10").replace("Qm 2", "Qm 4"), 100)
        self.assertEqual(self.data.point(101)["ue_count"], 2)
        self.assertEqual(self.data.point(101)["state"], "waiting")
        self.data.reset()
        self.assertEqual(self.data.ues, {})
        self.assertIsNone(self.data.last_log)

    def test_initialization_is_not_proof_of_inference(self):
        self.data.feed("Initialized TRT receiver", 100)
        self.assertEqual(self.data.point(101)["state"], "no_ue")
        self.data.feed("TensorRT: execution context unavailable; skipping receiver decode", 101)
        self.assertEqual(self.data.point(102)["state"], "error")

    def test_release_retains_record_without_live_measurements(self):
        self.data.feed(UL, 100)
        self.data.feed("573.501762 [NR_RRC] A [DL] (cellID bc614e, UE ID 3 RNTI ada2) Send RRC Release", 101)
        point = self.data.point(102)
        self.assertEqual(point["state"], "no_ue")
        self.assertEqual(point["ue_count"], 0)
        self.assertEqual(point["ues"][0]["rrc_state"], "released")
        self.assertIsNone(point["ues"][0]["bler"])
        self.assertIsNone(point["ues"][0]["ul_mbps"])
        self.assertEqual(len(self.data.point(1000)["ues"]), 1)

    def test_reconnection_resets_counters_and_restores_live_data(self):
        self.data.feed(UL, 100)
        self.data.feed("UE ada2: MAC: TX 100 RX 100 bytes", 100)
        self.data.feed("[NR_RRC] A [UL] (cellID bc614e, UE ID 4 RNTI ada2) Received RRCSetupComplete (RRC_CONNECTED reached)", 200)
        self.assertNotIn("bytes_at", self.data.ues["ada2"])
        self.data.feed(UL, 201)
        self.assertEqual(self.data.point(202)["ue_count"], 1)

    def test_cu_ue_id_is_not_misparsed_as_rnti(self):
        self.data.feed("572.77 [NGAP] I UE 3: Chose AMF 'OAI-AMF'", 100)
        self.assertEqual(self.data.ues, {})

    def test_recent_records_are_bounded(self):
        for rnti in range(140):
            self.data.feed(UL.replace("ada2", f"{rnti:04x}"), 100 + rnti)
        self.assertEqual(len(self.data.ues), server.MAX_RECENT_UES)
        self.assertNotIn("0000", self.data.ues)

    def test_configuration_is_parsed_without_executing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            conf = root / "gnb.conf"
            conf.write_text("ul_carrierBandwidth=24; ul_subcarrierSpacing=1; ul_frequencyBand=78; physCellId=0;")
            env = root / ".env"
            env.write_text('#GNB_EXTRA_OPTIONS="disabled"\nGNB_CONFIG="gnb.conf"\nGNB_EXTRA_OPTIONS="--loader.receiver.shlibversion _trt --MACRLCs.[0].ul_max_mcs 10"\nSECRET=dont-return-me\n')
            result = server.read_config(root, env)
            self.assertEqual(result["receiver"], "_trt")
            self.assertEqual(result["ul_max_mcs"], 10)
            self.assertEqual(result["scs_khz"], 30)
            self.assertEqual(result["slot_us"], 500)
            self.assertNotIn("dont-return-me", json.dumps(result))


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.Telemetry()))
        cls.thread = threading.Thread(target=cls.http.serve_forever)
        cls.thread.start()
        cls.base = "http://127.0.0.1:" + str(cls.http.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def test_api_and_assets(self):
        for path in ("/", "/style.css", "/app.js", "/api/state", "/api/health", "/api/export"):
            with urlopen(self.base + path) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                content = response.read()
                if path.startswith("/api/"):
                    json.loads(content)

    def test_paths_are_allowlisted(self):
        for path in ("/server.py", "/../../../config/b200/.env", "/%2e%2e/server.py"):
            with self.assertRaises(HTTPError) as result:
                urlopen(self.base + path)
            self.assertEqual(result.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
