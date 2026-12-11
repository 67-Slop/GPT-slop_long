import unittest
from pathlib import Path

from compiler import CompileError, QEMU, translate


BOOT = (Path(__file__).resolve().parents[1] / "examples/boot.long").read_text()


class BootTargetTests(unittest.TestCase):
    def test_uart_entry_uses_static_text(self):
        code = translate(BOOT, QEMU)
        self.assertIn("#![no_std]", code)
        self.assertIn("fn long_kernel_entry()", code)
        self.assertRegex(code, r"let v\d+ = uart_line\(v\d+\)")
        self.assertNotIn("String::from", code)
        self.assertNotIn("std::", code)

    def test_uart_is_target_specific(self):
        with self.assertRaisesRegex(CompileError, "内建声明"):
            translate(BOOT)

    def test_dynamic_text_requires_host(self):
        source = BOOT.replace('"本核已取得发言权。需要注意的是，能开口不代表具备调度能力。"',
                              '"首次" 续接 "发言"')
        with self.assertRaisesRegex(CompileError, "静态文本"):
            translate(source, QEMU)
