"""CLI for WebRTC Jitter Opus Pacer."""
import argparse
import json
from dataclasses import asdict
from typing import List, Optional
from .core import AdaptiveJitterBuffer, AudioPacket, OpusFramePacer


def run_simulation(packet_count: int = 30, jitter_spike_ms: float = 24.0, drop_every: int = 12) -> dict:
    jb = AdaptiveJitterBuffer(sample_rate=48000, frame_ms=20, initial_delay_ms=40.0)
    pacer = OpusFramePacer(sample_rate=48000, frame_ms=20, start_ms=0.0)
    for i in range(packet_count):
        pacer.enqueue_frame(payload_bytes=64 if i % 15 != 14 else 4, is_dtx=(i % 15 == 14))

    sent = []
    for i in range(packet_count):
        f = pacer.poll_send(i * 20.0)
        if f is not None:
            sent.append(f)

    # Deliver with simulated jitter & occasional packet loss / reordering
    for idx, f in enumerate(sent):
        if drop_every > 0 and idx > 0 and idx % drop_every == 0:
            continue
        jitter = jitter_spike_ms if (idx % 5 == 2) else 2.0
        jb.push_packet(AudioPacket(
            seq=f.seq,
            rtp_timestamp=f.rtp_timestamp,
            arrival_ms=f.scheduled_send_ms + jitter,
            payload_bytes=f.payload_bytes,
            is_dtx=f.is_dtx,
        ))

    actions = []
    t = 0.0
    for _ in range(packet_count + 4):
        act = jb.tick_playout(t)
        actions.append(asdict(act))
        t += 20.0

    return {"stats": asdict(jb.stats()), "sample_actions": actions[:10]}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="WebRTC adaptive jitter buffer and Opus frame pacer")
    parser.add_argument("--packets", type=int, default=30, help="Number of 20ms frames to simulate")
    parser.add_argument("--jitter-ms", type=float, default=24.0, help="Periodic network jitter spike in ms")
    parser.add_argument("--drop-every", type=int, default=12, help="Drop every Nth packet (0 disables)")
    args = parser.parse_args(argv)
    print(json.dumps(run_simulation(args.packets, args.jitter_ms, args.drop_every), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
