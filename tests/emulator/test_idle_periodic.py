"""Fast idle catch-up must preserve exact event identity, history and exposure."""
from dataclasses import asdict,replace
import unittest
from gma_emulator.engine import Engine
from gma_emulator.models import Profile,Source


class IdlePeriodicTests(unittest.TestCase):
    def test_bulk_matches_scalar_history_and_counts_at_fractional_periods(self):
        for rate in (8500,100000,12345):
            for phase in (0,1e-6,-1e-6):
                profile=Profile(source=Source(rate_hz=rate))
                now=[0];fast=Engine(profile,clock=lambda:now[0]);slow=Engine(profile,clock=lambda:now[0])
                for e in (fast,slow):e.set_equipment({'pulser':{'phase_s':phase}})
                slow._advance_idle_periodic=lambda target:False
                for target in (200_000_000,230_000_001):
                    now[0]=target;fast.advance();slow.advance()
                    self.assertEqual(fast.counts,slow.counts)
                    self.assertEqual(list(fast.pulses),list(slow.pulses))
                    self.assertEqual(list(fast.ledger),list(slow.ledger))
                    self.assertEqual(fast.exposure_ns,slow.exposure_ns)
                    self.assertEqual(fast.scheduler.next_signal_ns,slow.scheduler.next_signal_ns)

    def test_recording_disables_bulk_and_tiny_steps_stay_scalar(self):
        e=Engine(Profile(source=Source(rate_hz=100000)),clock=lambda:0)
        e.recorder=object()
        self.assertFalse(e._advance_idle_periodic(1_000_000_000))
        e.recorder=None
        self.assertFalse(e._advance_idle_periodic(1000))
        self.assertEqual(e.counts['generated_pulses'],0)

if __name__=='__main__':unittest.main()
