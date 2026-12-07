import contextlib
import io
import json
import unittest
from webrtc_jitter_opus_pacer import AdaptiveJitterBuffer, AudioPacket, OpusFramePacer
from webrtc_jitter_opus_pacer.cli import main


class TestWebRTCJitterOpusPacer(unittest.TestCase):
    def test_rfc3550_jitter_and_adaptive_delay_expand_on_spikes(self):
        jb = AdaptiveJitterBuffer(sample_rate=48000, frame_ms=20, initial_delay_ms=20.0)
        for i in range(12):
            spike = 35.0 if i % 2 == 1 else 0.0
            jb.push_packet(AudioPacket(seq=i, rtp_timestamp=i * 960, arrival_ms=i * 20.0 + spike, payload_bytes=64))
        stats = jb.stats()
        self.assertGreater(stats.current_jitter_ms, 5.0)
        self.assertGreater(stats.target_delay_ms, 30.0)

    def test_out_of_order_packets_reordered_cleanly(self):
        jb = AdaptiveJitterBuffer(initial_delay_ms=40.0)
        jb.push_packet(AudioPacket(seq=10, rtp_timestamp=9600, arrival_ms=0.0, payload_bytes=64))
        jb.push_packet(AudioPacket(seq=12, rtp_timestamp=11520, arrival_ms=42.0, payload_bytes=64))
        jb.push_packet(AudioPacket(seq=11, rtp_timestamp=10560, arrival_ms=45.0, payload_bytes=64))

        a0 = jb.tick_playout(40.0)
        a1 = jb.tick_playout(60.0)
        a2 = jb.tick_playout(80.0)
        self.assertEqual([a0.seq, a1.seq, a2.seq], [10, 11, 12])
        self.assertEqual([a0.action, a1.action, a2.action], ["play_frame", "play_frame", "play_frame"])

    def test_missing_packet_triggers_plc_and_late_arrival_is_dropped(self):
        jb = AdaptiveJitterBuffer(initial_delay_ms=20.0)
        jb.push_packet(AudioPacket(seq=1, rtp_timestamp=960, arrival_ms=0.0, payload_bytes=64))
        jb.push_packet(AudioPacket(seq=3, rtp_timestamp=2880, arrival_ms=25.0, payload_bytes=64))

        self.assertEqual(jb.tick_playout(20.0).seq, 1)
        plc = jb.tick_playout(40.0)
        self.assertEqual(plc.action, "plc_conceal")
        self.assertEqual(plc.seq, 2)

        # seq=2 arrives too late after PLC already played slot 2
        status = jb.push_packet(AudioPacket(seq=2, rtp_timestamp=1920, arrival_ms=55.0, payload_bytes=64))
        self.assertEqual(status, "dropped_late")
        self.assertEqual(jb.stats().packets_dropped_late, 1)
        self.assertEqual(jb.stats().plc_frames, 1)

    def test_sequence_number_16bit_wraparound(self):
        jb = AdaptiveJitterBuffer(initial_delay_ms=20.0)
        jb.push_packet(AudioPacket(seq=65534, rtp_timestamp=1000, arrival_ms=0.0, payload_bytes=64))
        jb.push_packet(AudioPacket(seq=65535, rtp_timestamp=1960, arrival_ms=20.0, payload_bytes=64))
        jb.push_packet(AudioPacket(seq=0, rtp_timestamp=2920, arrival_ms=40.0, payload_bytes=64))

        self.assertEqual(jb.tick_playout(20.0).seq, 65534)
        self.assertEqual(jb.tick_playout(40.0).seq, 65535)
        self.assertEqual(jb.tick_playout(60.0).seq, 0)

    def test_opus_frame_pacer_enforces_20ms_cadence(self):
        p2 = OpusFramePacer(sample_rate=48000, frame_ms=20, start_ms=100.0)
        p2.enqueue_frame(64)
        p2.enqueue_frame(4, is_dtx=True)
        self.assertIsNone(p2.poll_send(99.0))
        first = p2.poll_send(103.0)
        self.assertEqual(first.seq, 0)
        self.assertEqual(first.rtp_timestamp, 0)
        self.assertIsNone(p2.poll_send(119.0))
        second = p2.poll_send(121.0)
        self.assertEqual(second.seq, 1)
        self.assertEqual(second.rtp_timestamp, 960)
        self.assertTrue(second.is_dtx)

    def test_cli_runs_simulation(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["--packets", "24", "--jitter-ms", "20.0", "--drop-every", "8"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertGreater(data["stats"]["packets_played"], 10)
        self.assertGreaterEqual(data["stats"]["plc_frames"], 1)
