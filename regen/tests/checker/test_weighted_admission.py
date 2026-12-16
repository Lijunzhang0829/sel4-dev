"""Slot and memory admission must be atomic and exception-safe."""
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import Mock

from regen.checker.check_executor import NativeResources


class WeightedAdmissionTests(unittest.TestCase):
    def test_memory_full_blocks_job_with_slots_available(self):
        pool = NativeResources(slots=4, resident_limit=4, native_memory_units=4)
        self.addCleanup(pool.close)
        started = threading.Event()

        def check():
            with pool.lease(Mock(), memory_units=1):
                started.set()

        with ThreadPoolExecutor(1) as executor:
            with pool.lease(Mock(), memory_units=2), pool.lease(Mock(), memory_units=2):
                future = executor.submit(check)
                with pool.condition:
                    self.assertTrue(pool.condition.wait_for(lambda: len(pool.queue) == 1, timeout=1))
                    self.assertEqual(len(pool.active), 2)
                    self.assertEqual(pool.active_memory_units, 4)
                    self.assertFalse(started.is_set())
            future.result(timeout=2)
        self.assertTrue(started.is_set())
        self.assertEqual(pool.active_memory_units, 0)

    def test_oversize_nested_and_failed_jobs_release_exact_capacity(self):
        pool = NativeResources(slots=1, resident_limit=1, native_memory_units=2)
        self.addCleanup(pool.close)
        owner = Mock()
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            with pool.lease(owner, memory_units=4), pool.lease(owner, memory_units=2):
                self.assertEqual(pool.active_memory_units, 2)
                raise RuntimeError('interrupted')
        self.assertEqual(pool.active_memory_units, 0)
        owner.close_prefix.side_effect = RuntimeError('cleanup')
        with self.assertRaisesRegex(RuntimeError, 'cleanup'):
            with pool.lease(Mock()):
                self.fail('failed eviction cannot admit a job')
        self.assertEqual(pool.active_memory_units, 0)
        owner.close_prefix.side_effect = None
        with pool.lease(Mock()):
            self.assertEqual(pool.active_memory_units, 1)

    def test_memory_cap_is_opt_in_and_validated(self):
        self.assertNotIn('native_memory_units', NativeResources().policy)
        for value in (True, 0, -1, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                NativeResources(native_memory_units=value)
