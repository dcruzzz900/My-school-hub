import os, subprocess, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

class ScoreEntrySerial(unittest.TestCase):
    def test_score_entry_serial_scenarios(self):
        r = subprocess.run([sys.executable, "-W", "ignore", os.path.join(ROOT, "tests", "score_entry_serial_scenarios.py")], cwd=ROOT, capture_output=True, text=True, timeout=280)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-2000:])

if __name__ == "__main__":
    unittest.main()
