"""Adaptive jitter buffer and 20ms Opus/PCM packet pacer following RFC 3550."""
import heapq
import math
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple


@dataclass
class AudioPacket:
    """Inbound RTP/WebRTC audio frame packet."""

    seq: int
    rtp_timestamp: int
    arrival_ms: float
    payload_bytes: int
    is_dtx: bool = False
    fec_recovered: bool = False


@dataclass
class PlayoutAction:
    """Decision produced at a 20ms playout tick."""

    playout_ms: float
    action: str  # "play_frame", "plc_conceal", "dtx_comfort_noise", "buffering_wait", "accelerate_drop"
    seq: Optional[int]
    rtp_timestamp: Optional[int]
    buffer_depth_ms: float
    target_delay_ms: float
    jitter_ms: float


@dataclass
class JitterStats:
    """Aggregate jitter, playout delay, packet loss, and PLC telemetry."""

    packets_received: int
    packets_played: int
    packets_dropped_late: int
    packets_dropped_overflow: int
    packets_duplicate: int
    plc_frames: int
    dtx_frames: int
    fec_recoveries: int
    current_jitter_ms: float
    peak_jitter_ms: float
    target_delay_ms: float
    underrun_rate: float
    loss_concealment_rate: float


@dataclass
class PacedFrame:
    """Outbound frame scheduled by the 20ms Opus pacer."""

    seq: int
    rtp_timestamp: int
    scheduled_send_ms: float
    actual_send_ms: float
    payload_bytes: int
    is_dtx: bool


def _seq_diff(a: int, b: int) -> int:
    """Signed 16-bit RTP sequence difference (a - b) handling wraparound."""
    diff = (a - b) & 0xFFFF
    if diff >= 0x8000:
        diff -= 0x10000
    return diff


class AdaptiveJitterBuffer:
    """RFC 3550 interarrival jitter estimator and adaptive playout reorder buffer."""

    def __init__(
        self,
        sample_rate: int = 48000,
        frame_ms: int = 20,
        min_delay_ms: float = 20.0,
        max_delay_ms: float = 400.0,
        initial_delay_ms: float = 40.0,
        safety_sigma: float = 2.5,
        max_buffer_packets: int = 40,
    ) -> None:
        if sample_rate <= 0 or frame_ms <= 0:
            raise ValueError("sample_rate and frame_ms must be positive")
        if min_delay_ms > max_delay_ms:
            raise ValueError("min_delay_ms cannot exceed max_delay_ms")
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.samples_per_frame = int((sample_rate * frame_ms) / 1000)
        self.min_delay_ms = min_delay_ms
        self.max_delay_ms = max_delay_ms
        self.target_delay_ms = max(min_delay_ms, min(max_delay_ms, initial_delay_ms))
        self.safety_sigma = safety_sigma
        self.max_buffer_packets = max_buffer_packets

        self._jitter_ms: float = 0.0
        self._peak_jitter_ms: float = 0.0
        self._recent_abs_d: Deque[float] = deque(maxlen=50)
        self._last_arrival_ms: Optional[float] = None
        self._last_rtp_ts: Optional[int] = None

        self._heap: List[Tuple[int, AudioPacket]] = []
        self._buffered_seqs: Dict[int, AudioPacket] = {}
        self._next_play_seq: Optional[int] = None
        self._playout_started: bool = False
        self._first_arrival_ms: Optional[float] = None

        # Telemetry counters
        self._packets_received = 0
        self._packets_played = 0
        self._packets_dropped_late = 0
        self._packets_dropped_overflow = 0
        self._packets_duplicate = 0
        self._plc_frames = 0
        self._dtx_frames = 0
        self._fec_recoveries = 0

    def _rtp_to_ms(self, rtp_delta: int) -> float:
        return (rtp_delta / float(self.sample_rate)) * 1000.0

    def _update_rfc3550_jitter(self, packet: AudioPacket) -> None:
        if self._last_arrival_ms is not None and self._last_rtp_ts is not None:
            rtp_delta_ms = self._rtp_to_ms(packet.rtp_timestamp - self._last_rtp_ts)
            transit_delta = (packet.arrival_ms - self._last_arrival_ms) - rtp_delta_ms
            abs_d = abs(transit_delta)
            # RFC 3550 Section 6.4.1: J(i) = J(i-1) + (|D(i-1,i)| - J(i-1)) / 16
            self._jitter_ms += (abs_d - self._jitter_ms) / 16.0
            if self._jitter_ms > self._peak_jitter_ms:
                self._peak_jitter_ms = self._jitter_ms
            self._recent_abs_d.append(abs_d)
            self._adapt_target_delay()
        self._last_arrival_ms = packet.arrival_ms
        self._last_rtp_ts = packet.rtp_timestamp

    def _adapt_target_delay(self) -> None:
        if not self._recent_abs_d:
            return
        mean_d = sum(self._recent_abs_d) / float(len(self._recent_abs_d))
        var_d = sum((x - mean_d) ** 2 for x in self._recent_abs_d) / float(len(self._recent_abs_d))
        std_d = math.sqrt(var_d)
        desired = max(self.min_delay_ms, self._jitter_ms * 2.0 + self.safety_sigma * std_d + self.frame_ms)
        desired = min(self.max_delay_ms, desired)
        # Fast attack on jitter spikes, gentle exponential decay when network calms
        if desired > self.target_delay_ms:
            self.target_delay_ms = 0.65 * desired + 0.35 * self.target_delay_ms
        else:
            self.target_delay_ms = 0.08 * desired + 0.92 * self.target_delay_ms

    def _canonical_order_key(self, seq: int) -> int:
        if self._next_play_seq is None:
            return seq
        return self._next_play_seq + _seq_diff(seq, self._next_play_seq)

    def push_packet(self, packet: AudioPacket) -> str:
        """Ingest an inbound packet; returns status ('queued', 'duplicate', 'dropped_late', 'dropped_overflow')."""
        self._packets_received += 1
        if packet.fec_recovered:
            self._fec_recoveries += 1
        self._update_rfc3550_jitter(packet)

        seq = packet.seq & 0xFFFF
        if self._first_arrival_ms is None:
            self._first_arrival_ms = packet.arrival_ms
        if self._next_play_seq is None:
            self._next_play_seq = seq
        elif _seq_diff(seq, self._next_play_seq) < 0:
            self._packets_dropped_late += 1
            return "dropped_late"

        if seq in self._buffered_seqs:
            self._packets_duplicate += 1
            return "duplicate"

        if len(self._buffered_seqs) >= self.max_buffer_packets:
            # Drop oldest queued frame to prevent unbounded latency growth
            while self._heap:
                _, old_pkt = heapq.heappop(self._heap)
                old_seq = old_pkt.seq & 0xFFFF
                if old_seq in self._buffered_seqs:
                    del self._buffered_seqs[old_seq]
                    self._packets_dropped_overflow += 1
                    if _seq_diff(old_seq, self._next_play_seq) >= 0:
                        self._next_play_seq = (old_seq + 1) & 0xFFFF
                    break

        order_key = self._canonical_order_key(seq)
        self._buffered_seqs[seq] = packet
        heapq.heappush(self._heap, (order_key, packet))
        return "queued"

    def buffer_depth_ms(self) -> float:
        return len(self._buffered_seqs) * float(self.frame_ms)

    def _pop_next_valid(self) -> Optional[AudioPacket]:
        while self._heap:
            _, pkt = heapq.heappop(self._heap)
            s = pkt.seq & 0xFFFF
            if s in self._buffered_seqs:
                del self._buffered_seqs[s]
                return pkt
        return None

    def tick_playout(self, playout_ms: float) -> PlayoutAction:
        """Advance playout clock by one 20ms frame tick and emit playout/PLC action."""
        if self._next_play_seq is None:
            return PlayoutAction(
                playout_ms=playout_ms,
                action="buffering_wait",
                seq=None,
                rtp_timestamp=None,
                buffer_depth_ms=0.0,
                target_delay_ms=round(self.target_delay_ms, 2),
                jitter_ms=round(self._jitter_ms, 2),
            )

        if not self._playout_started:
            buffered_ms = self.buffer_depth_ms()
            waited_ms = playout_ms - (self._first_arrival_ms or playout_ms)
            if buffered_ms < self.target_delay_ms and waited_ms < self.target_delay_ms:
                return PlayoutAction(
                    playout_ms=playout_ms,
                    action="buffering_wait",
                    seq=None,
                    rtp_timestamp=None,
                    buffer_depth_ms=round(buffered_ms, 2),
                    target_delay_ms=round(self.target_delay_ms, 2),
                    jitter_ms=round(self._jitter_ms, 2),
                )
            self._playout_started = True

        # Accelerate/trim excess delay if buffer grew > 2.0x target delay
        if self.buffer_depth_ms() > max(self.target_delay_ms * 2.0, self.frame_ms * 4):
            dropped = self._pop_next_valid()
            if dropped is not None:
                self._packets_dropped_overflow += 1
                self._next_play_seq = (dropped.seq + 1) & 0xFFFF

        expected = self._next_play_seq
        if expected in self._buffered_seqs:
            pkt = self._buffered_seqs.pop(expected)
            self._next_play_seq = (expected + 1) & 0xFFFF
            if pkt.is_dtx:
                self._dtx_frames += 1
                action = "dtx_comfort_noise"
            else:
                self._packets_played += 1
                action = "play_frame"
            return PlayoutAction(
                playout_ms=playout_ms,
                action=action,
                seq=pkt.seq,
                rtp_timestamp=pkt.rtp_timestamp,
                buffer_depth_ms=round(self.buffer_depth_ms(), 2),
                target_delay_ms=round(self.target_delay_ms, 2),
                jitter_ms=round(self._jitter_ms, 2),
            )

        # Expected packet missing -> Packet Loss Concealment (PLC)
        self._plc_frames += 1
        self._next_play_seq = (expected + 1) & 0xFFFF
        return PlayoutAction(
            playout_ms=playout_ms,
            action="plc_conceal",
            seq=expected,
            rtp_timestamp=None,
            buffer_depth_ms=round(self.buffer_depth_ms(), 2),
            target_delay_ms=round(self.target_delay_ms, 2),
            jitter_ms=round(self._jitter_ms, 2),
        )

    def stats(self) -> JitterStats:
        total_out = self._packets_played + self._plc_frames + self._dtx_frames
        underrun = (self._plc_frames / float(total_out)) if total_out > 0 else 0.0
        return JitterStats(
            packets_received=self._packets_received,
            packets_played=self._packets_played,
            packets_dropped_late=self._packets_dropped_late,
            packets_dropped_overflow=self._packets_dropped_overflow,
            packets_duplicate=self._packets_duplicate,
            plc_frames=self._plc_frames,
            dtx_frames=self._dtx_frames,
            fec_recoveries=self._fec_recoveries,
            current_jitter_ms=round(self._jitter_ms, 3),
            peak_jitter_ms=round(self._peak_jitter_ms, 3),
            target_delay_ms=round(self.target_delay_ms, 2),
            underrun_rate=round(underrun, 4),
            loss_concealment_rate=round(underrun, 4),
        )


class OpusFramePacer:
    """Steady 20ms outbound Opus/PCM frame pacer with drift compensation."""

    def __init__(self, sample_rate: int = 48000, frame_ms: int = 20, start_ms: float = 0.0) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.samples_per_frame = int((sample_rate * frame_ms) / 1000)
        self._seq = 0
        self._rtp_ts = 0
        self._next_send_ms = start_ms
        self._queue: Deque[Tuple[int, bool]] = deque()

    def enqueue_frame(self, payload_bytes: int, is_dtx: bool = False) -> None:
        self._queue.append((payload_bytes, is_dtx))

    def poll_send(self, now_ms: float) -> Optional[PacedFrame]:
        """Emit the next 20ms frame if wall-clock now_ms has reached scheduled tick."""
        if not self._queue or now_ms < self._next_send_ms:
            return None
        payload_bytes, is_dtx = self._queue.popleft()
        frame = PacedFrame(
            seq=self._seq,
            rtp_timestamp=self._rtp_ts,
            scheduled_send_ms=round(self._next_send_ms, 2),
            actual_send_ms=round(now_ms, 2),
            payload_bytes=payload_bytes,
            is_dtx=is_dtx,
        )
        self._seq = (self._seq + 1) & 0xFFFF
        self._rtp_ts = (self._rtp_ts + self.samples_per_frame) & 0xFFFFFFFF
        # Keep fixed cadence anchored to ideal grid unless drift > 5 frames
        self._next_send_ms += self.frame_ms
        if now_ms - self._next_send_ms > self.frame_ms * 5:
            self._next_send_ms = now_ms + self.frame_ms
        return frame
