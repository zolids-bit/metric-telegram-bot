import unittest
from arithmetic import replay, unpack_bin, claim_scaled, format_units

class ArithmeticTests(unittest.TestCase):
    def test_replay(self):
        self.assertEqual(replay([{'salt':3,'bin':-4,'shares_delta':20},{'salt':3,'bin':-4,'shares_delta':-5},{'salt':4,'bin':-4,'shares_delta':7}]),{(3,-4):15,(4,-4):7})
    def test_missing_history(self):
        with self.assertRaises(ValueError):
            replay([{'salt':0,'bin':0,'shares_delta':-1}])
    def test_packing(self):
        self.assertEqual(unpack_bin(123 | (456<<104) | (789<<208)),(123,456))
    def test_claim(self):
        self.assertEqual(claim_scaled(101,2,3),67)
        with self.assertRaises(ValueError):
            claim_scaled(100,4,3)
    def test_units(self):
        self.assertEqual(format_units(1234567,6),'1.234567')
        self.assertEqual(format_units(1,18),'0.000000000000000001')

if __name__ == '__main__':
    unittest.main()
